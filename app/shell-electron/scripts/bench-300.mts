/**
 * full 300-image benchmark against the real built Electron app + Python core sidecar.
 *
 * Usage (from repo root or app/shell-electron):
 *   node app/shell-electron/scripts/bench-300.mts [--flipbook] [--cold] [--out <json_path>]
 */
import { type CoreClient, call, createCoreClient } from "@komadirector/core-client";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { parseArgs } from "node:util";
import { _electron, type ElectronApplication, type Locator, type Page } from "playwright-core";
import { guardDialogs } from "../../test/native-dialogs.ts";
import { seedFlipbook } from "../../test/flipbook-fixture.ts";
import { CoreProcess, developmentCore } from "../src/core.ts";

interface ProcSample {
  ts: number;
  ws: number;
  private: number;
  procs: number;
  by_kind: Record<string, [number, number]>;
  took_focus: boolean;
}

interface ProcessMemorySummary {
  ws_mb: number;
  private_mb: number;
}

interface WindowMemorySummary {
  samples: number;
  ws_mb: number;
  private_mb: number;
  procs_max: number;
  by_process: Record<string, ProcessMemorySummary>;
}

interface LatencyStats {
  count: number;
  p50Ms: number;
  p95Ms: number;
  maxMs: number;
}

interface ScrollStats {
  frames: number;
  avgFps: number;
  p50: number;
  p95: number;
  p99: number;
  max: number;
  over25ms: number;
  over50ms: number;
}

const IMAGE_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".webp"]);
const THUMB_TIERS = new Set(["128", "256", "512"]);
const TARGET_CUTS = 300;
const SCROLL_SPEED_PX_PER_SEC = 4000;

const electronRoot = path.resolve(import.meta.dirname, "..");
const repoRoot = path.resolve(electronRoot, "../..");
const coreDir = path.join(repoRoot, "core");
const sampleScriptPath = path.join(coreDir, "tools", "sample_proc_tree.py");

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));
const round1 = (value: number): number => Math.round(value * 10) / 10;
const toMiB = (bytes: number): number => round1(bytes / (1024 * 1024));

function mean(values: readonly number[]): number {
  if (values.length === 0) return 0;
  return values.reduce((sum, v) => sum + v, 0) / values.length;
}

function percentile(values: readonly number[], q: number): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.round(q * (sorted.length - 1))));
  return sorted[idx] ?? 0;
}

function summarizeLatency(samplesMs: readonly number[]): LatencyStats {
  if (samplesMs.length === 0) {
    return { count: 0, p50Ms: 0, p95Ms: 0, maxMs: 0 };
  }
  const sorted = [...samplesMs].sort((a, b) => a - b);
  return {
    count: sorted.length,
    p50Ms: round1(percentile(sorted, 0.5)),
    p95Ms: round1(percentile(sorted, 0.95)),
    maxMs: round1(sorted[sorted.length - 1] ?? 0),
  };
}

function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function until<T>(read: () => Promise<T>, done: (value: T) => boolean, what: string, ms = 30_000): Promise<T> {
  const deadline = Date.now() + ms;
  for (;;) {
    const value = await read();
    if (done(value)) return value;
    if (Date.now() > deadline) {
      throw new Error(`timed out waiting for ${what}; last value: ${JSON.stringify(value)}`);
    }
    await sleep(100);
  }
}

function printUsage(): void {
  console.log(`Usage: node app/shell-electron/scripts/bench-300.mts [options]

Options:
  --images <dir>       Source image folder (default: ../../build/testdata/images-synthetic)
  --scroll-sec <N>     Continuous rAF scroll duration in seconds (default: 60)
  --zooms <N>          Number of zoom cycles (default: 10)
  --flipbook           Also measure current-gap playback at 8/12 fps and all keys at 12 fps
  --dpr <N>            Override Electron's device pixel ratio for comparison runs
  --cold               Delete <projectDir>/cache/thumbs before launching Electron
  --project-dir <dir>  Create or reuse project here (default: temporary directory cleaned on exit)
  --out <json_path>    Write structured JSON summary to file
  -h, --help           Show this help text`);
}

async function listSourceImages(imagesDir: string): Promise<string[]> {
  const entries = await readdir(imagesDir, { withFileTypes: true });
  return entries
    .filter((entry) => entry.isFile() && IMAGE_EXTENSIONS.has(path.extname(entry.name).toLowerCase()))
    .map((entry) => path.join(imagesDir, entry.name))
    .sort((a, b) => a.localeCompare(b, "en", { numeric: true }));
}

async function prepareProject(projectDir: string, imagesDir: string, cold: boolean): Promise<string> {
  const prepConfig = await mkdtemp(path.join(tmpdir(), "komadirector-bench-prep-"));
  const prepCore = new CoreProcess({
    ...developmentCore(coreDir),
    env: { KOMADIRECTOR_CONFIG_DIR: prepConfig },
  });
  try {
    const status = await prepCore.start();
    if (!status.endpoint) throw new Error(`prep core failed to start: ${status.message}`);
    const client = createCoreClient(status.endpoint);
    const hasProject = existsSync(path.join(projectDir, "project.json"));

    if (hasProject) {
      const resolvedDir = await realpath(projectDir);
      const view = await call(client.api.POST("/project/open", { body: { folder: resolvedDir } }));
      if (view.project.cuts.length < TARGET_CUTS) {
        const files = await listSourceImages(imagesDir);
        const needed = TARGET_CUTS - view.project.cuts.length;
        if (files.length < needed) {
          throw new Error(`need ${needed} more images in ${imagesDir}, found ${files.length}`);
        }
        await call(client.api.POST("/cuts/import", { body: { files: files.slice(0, needed) } }));
      }
      await call(client.api.POST("/project/close"));
      if (cold) {
        await rm(path.join(resolvedDir, "cache", "thumbs"), { recursive: true, force: true, maxRetries: 5 });
      }
      return resolvedDir;
    }

    const files = await listSourceImages(imagesDir);
    if (files.length < TARGET_CUTS) {
      throw new Error(`expected at least ${TARGET_CUTS} images in ${imagesDir}, found ${files.length}`);
    }
    await mkdir(projectDir, { recursive: true });
    const resolvedDir = await realpath(projectDir);
    await call(client.api.POST("/project/create", { body: { folder: resolvedDir } }));
    await call(client.api.POST("/cuts/import", { body: { files: files.slice(0, TARGET_CUTS) } }));
    await call(client.api.POST("/project/close"));
    if (cold) {
      await rm(path.join(resolvedDir, "cache", "thumbs"), { recursive: true, force: true, maxRetries: 5 });
    }
    return resolvedDir;
  } finally {
    await prepCore.stop();
    await rm(prepConfig, { recursive: true, force: true, maxRetries: 5 });
  }
}

async function waitVisibleThumbsDecoded(page: Page): Promise<number> {
  await page.locator('[data-testid="cut-cell"] img').first().waitFor({ timeout: 30_000 });
  return page.evaluate(async () => {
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
    return visibleImgs.length;
  });
}

async function dragCell(page: Page, from: Locator, to: Locator, side: "left" | "right"): Promise<void> {
  const fromBox = await from.boundingBox();
  const toBox = await to.boundingBox();
  if (!fromBox || !toBox) throw new Error("drag target has no bounding box");
  await page.mouse.move(fromBox.x + fromBox.width / 2, fromBox.y + fromBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(fromBox.x + fromBox.width / 2 + 10, fromBox.y + fromBox.height / 2, { steps: 3 });
  const targetX = side === "left" ? toBox.x + toBox.width * 0.2 : toBox.x + toBox.width * 0.8;
  await page.mouse.move(targetX, toBox.y + toBox.height / 2, { steps: 12 });
  await page.locator("[data-testid=drop-line]").waitFor({ timeout: 10_000 });
  await page.mouse.up();
  await page.locator("[data-testid=drop-line]").waitFor({ state: "detached", timeout: 10_000 });
  await page.waitForTimeout(100);
}

async function cutOrder(client: CoreClient): Promise<string[]> {
  return (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
}

async function corePid(app: ElectronApplication): Promise<number | null> {
  return app.evaluate(
    () => (globalThis as unknown as { __komaDirectorTest?: { corePid(): number | null } }).__komaDirectorTest?.corePid() ?? null,
  );
}

function sliceWindow(samples: readonly ProcSample[], t0: number, t1: number): ProcSample[] {
  const direct = samples.filter((s) => s.ts >= t0 && s.ts <= t1);
  if (direct.length > 0) return direct;
  // Fall back to the nearest sample at or before t1 when a short phase falls between 0.5s ticks.
  const before = samples.filter((s) => s.ts <= t1);
  const last = before[before.length - 1] ?? samples[0];
  return last ? [last] : [];
}

function summarizeWindow(samples: readonly ProcSample[], t0: number, t1: number): WindowMemorySummary {
  const win = sliceWindow(samples, t0, t1);
  if (win.length === 0) {
    return { samples: 0, ws_mb: 0, private_mb: 0, procs_max: 0, by_process: {} };
  }
  const kinds = [...new Set(win.flatMap((s) => Object.keys(s.by_kind)))].sort();
  const byProcess: Record<string, ProcessMemorySummary> = {};
  for (const kind of kinds) {
    byProcess[kind] = {
      ws_mb: toMiB(mean(win.map((s) => s.by_kind[kind]?.[0] ?? 0))),
      private_mb: toMiB(mean(win.map((s) => s.by_kind[kind]?.[1] ?? 0))),
    };
  }
  return {
    samples: win.length,
    ws_mb: toMiB(mean(win.map((s) => s.ws))),
    private_mb: toMiB(mean(win.map((s) => s.private))),
    procs_max: Math.max(...win.map((s) => s.procs)),
    by_process: byProcess,
  };
}

function peakWindow(samples: readonly ProcSample[], t0: number, t1: number): ProcessMemorySummary {
  const win = sliceWindow(samples, t0, t1);
  if (win.length === 0) return { ws_mb: 0, private_mb: 0 };
  return {
    ws_mb: toMiB(Math.max(...win.map((s) => s.ws))),
    private_mb: toMiB(Math.max(...win.map((s) => s.private))),
  };
}

async function measureFlipbook(page: Page, fps: 8 | 12, scope: "gap" | "timeline", seconds: number) {
  await page.getByLabel("Playback scope").selectOption(scope);
  await page.getByLabel("Playback speed").selectOption(String(fps));
  const t0 = Date.now();
  const frames = await page.evaluate(async (durationMs) => {
    const canvas = document.querySelector<HTMLCanvasElement>(".flipbook-stage");
    const play = Array.from(document.querySelectorAll<HTMLButtonElement>(".flipbook-controls button"))
      .find((button) => button.textContent === "Play");
    if (!canvas || !play) throw new Error("flipbook controls missing");
    const samples: { id: string; time: number }[] = [];
    const observer = new MutationObserver(() => {
      const id = canvas.dataset.frame;
      if (id && samples.at(-1)?.id !== id) samples.push({ id, time: performance.now() });
    });
    observer.observe(canvas, { attributes: true, attributeFilter: ["data-frame"] });
    try {
      play.click();
      await new Promise((resolve) => setTimeout(resolve, durationMs));
      return samples;
    } finally {
      observer.disconnect();
    }
  }, seconds * 1000);
  const t1 = Date.now();
  await page.getByRole("button", { name: "Pause", exact: true }).click();
  const intervals = frames.slice(1).map(({ time }, i) => time - frames[i]!.time);
  const avgFps = round1(1000 / mean(intervals));
  const distinct = new Set(frames.map(({ id }) => id)).size;
  const durations = summarizeLatency(intervals);
  if (distinct < (scope === "timeline" ? TARGET_CUTS : 5) || avgFps < fps * 0.95 || durations.p95Ms > 1500 / fps) {
    throw new Error(`Flipbook ${scope} ${fps} fps missed its cadence: ${JSON.stringify({ distinct, avgFps, durations })}`);
  }
  return { fps, scope, distinct, avgFps, durations, t0, t1 };
}

async function run(): Promise<void> {
  const { values } = parseArgs({
    options: {
      images: { type: "string" },
      "scroll-sec": { type: "string", default: "60" },
      zooms: { type: "string", default: "10" },
      flipbook: { type: "boolean" },
      dpr: { type: "string" },
      cold: { type: "boolean", default: false },
      "project-dir": { type: "string" },
      out: { type: "string" },
      help: { type: "boolean", short: "h", default: false },
    },
    strict: true,
  });

  if (values.help) {
    printUsage();
    return;
  }

  const scrollSec = Number(values["scroll-sec"]);
  const zooms = Number(values.zooms);
  const deviceScale = values.dpr ? Number(values.dpr) : undefined;
  if (!Number.isFinite(scrollSec) || scrollSec < 0) {
    throw new Error(`invalid --scroll-sec: ${values["scroll-sec"]}`);
  }
  if (!Number.isInteger(zooms) || zooms < 0) {
    throw new Error(`invalid --zooms: ${values.zooms}`);
  }
  if (deviceScale !== undefined && (!Number.isFinite(deviceScale) || deviceScale <= 0)) {
    throw new Error(`invalid --dpr: ${values.dpr}`);
  }

  const mainBundle = path.join(electronRoot, "dist", "main.cjs");
  const uiIndex = path.resolve(electronRoot, "../ui/dist/index.html");
  if (!existsSync(mainBundle) || !existsSync(uiIndex)) {
    throw new Error("built app not found; run `npm run build` in app/ before running bench-300.mts");
  }

  const imagesDir = values.images
    ? path.resolve(values.images)
    : path.resolve(electronRoot, "../../build/testdata/images-synthetic");
  const keepProject = values["project-dir"] !== undefined;
  const tempWorkDir = keepProject ? null : await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-bench300-")));
  const rawProjectDir = values["project-dir"] ? path.resolve(values["project-dir"]) : path.join(tempWorkDir!, "project");
  const outPath = values.out ? path.resolve(values.out) : null;

  const electronConfigDir = await mkdtemp(path.join(tmpdir(), "komadirector-bench-cfg-"));
  const sampleDir = await mkdtemp(path.join(tmpdir(), "komadirector-bench-samples-"));
  const samplesPath = path.join(sampleDir, "samples.jsonl");

  let app: ElectronApplication | null = null;
  let sampler: ReturnType<typeof spawn> | null = null;
  const samplerStderr: string[] = [];
  let spawnedCorePid: number | null = null;

  try {
    const projectDir = await prepareProject(rawProjectDir, imagesDir, values.cold);

    const dialogs = await guardDialogs("bench-300"); // bundles on the first call: before the clock starts
    const tLaunch = Date.now();
    app = await _electron.launch({
      args: [
        ...(process.platform === "linux" ? ["--no-sandbox"] : []),
        ...(deviceScale === undefined ? [] : [`--force-device-scale-factor=${deviceScale}`]),
        ...dialogs.args,
        electronRoot,
      ],
      env: {
        ...process.env,
        KOMADIRECTOR_TEST: "1",
        KOMADIRECTOR_CONFIG_DIR: electronConfigDir,
        // Electron's profile next to the core's settings, removed with them (never the user's profile).
        KOMADIRECTOR_USER_DATA_DIR: path.join(electronConfigDir, "electron-profile"),
        ...dialogs.env,
      } as Record<string, string>,
    });

    dialogs.watch(app.process());
    const electronPid = app.process().pid ?? (await app.evaluate(() => process.pid));
    sampler = spawn(
      "uv",
      [
        "run",
        "--native-tls",
        "--with",
        "psutil",
        sampleScriptPath,
        "--pid",
        String(electronPid),
        "--interval",
        "0.5",
        "--out",
        samplesPath,
      ],
      {
        cwd: coreDir,
        stdio: ["pipe", "ignore", "pipe"],
        windowsHide: true,
      },
    );
    sampler.stdin?.on("error", () => undefined);
    sampler.stderr?.on("data", (chunk: Buffer) => {
      samplerStderr.push(chunk.toString("utf-8"));
      if (samplerStderr.length > 50) samplerStderr.shift();
    });

    const page = await app.firstWindow();
    await page.waitForFunction(() => "komaDirectorShell" in window, undefined, { timeout: 30_000 });

    const gridImageWidths = new Set<string>();
    let trackGridWidths = true;
    page.on("request", (req) => {
      if (!trackGridWidths) return;
      try {
        const url = new URL(req.url());
        if (url.pathname.startsWith("/img/")) {
          gridImageWidths.add(url.searchParams.get("w") ?? "");
        }
      } catch {
        // Ignore malformed URLs from non-HTTP schemes.
      }
    });

    let browserWindowFocused = false;
    const sampleFocus = async (): Promise<void> => {
      if (!app) return;
      const focused = await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null);
      if (focused) browserWindowFocused = true;
    };

    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("no-project").waitFor({ timeout: 30_000 });
    spawnedCorePid = await corePid(app);

    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; value: { endpoint?: { baseUrl: string; token: string } } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    if (!endpoint) throw new Error("core endpoint missing after core ready");
    const client = createCoreClient(endpoint);

    await app.evaluate(({ dialog }, dir) => {
      dialog.showOpenDialog = (async () => ({ canceled: false, filePaths: [dir] })) as typeof dialog.showOpenDialog;
    }, projectDir);

    const tOpenStart = Date.now();
    await page.getByRole("button", { name: "Open project…" }).click();
    await page.getByTestId("project-name").filter({ hasNotText: "No project" }).waitFor({ timeout: 30_000 });
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("cut-count").filter({ hasText: `${TARGET_CUTS} cuts` }).waitFor({ timeout: 30_000 });
    const firstScreenThumbs = await waitVisibleThumbsDecoded(page);
    const startupToFirstScreenMs = Date.now() - tLaunch;
    const openToFirstScreenMs = Date.now() - tOpenStart;
    await sampleFocus();

    const tIdleStart = Date.now();
    await sleep(5000);
    const tIdleEnd = Date.now();
    await sampleFocus();

    const initialDomCells = await page.locator("[data-testid=cut-cell]").count();
    if (initialDomCells <= 0 || initialDomCells >= 120) {
      throw new Error(`expected virtualized DOM cells in (0, 120), got ${initialDomCells}`);
    }

    const flipbookSamples = [];
    let fillStripRows = 0;
    const dpr = await page.evaluate(() => devicePixelRatio);
    if (values.flipbook) {
      await seedFlipbook(client);
      await page.getByTestId("workspace-fill").click();
      await page.getByRole("button", { name: "Flipbook", exact: true }).click();
      await page.locator(".flipbook-stage[data-frame]").waitFor();
      flipbookSamples.push(await measureFlipbook(page, 8, "gap", 10));
      flipbookSamples.push(await measureFlipbook(page, 12, "gap", 10));
      flipbookSamples.push(await measureFlipbook(page, 12, "timeline", 60));
      fillStripRows = await page.locator(".strip-cut, .strip-gap").count();
      await page.getByTestId("workspace-arrange").click();
    }

    // Continuous rAF scrolling at 4000 px/s down and up.
    const tScrollStart = Date.now();
    const scrollStats = await page.evaluate(
      async ({ durationSec, speed }) => {
        const el = document.querySelector<HTMLElement>('[data-testid="cut-grid"]');
        if (!el) throw new Error("cut-grid not found");
        if (el.scrollHeight <= el.clientHeight) {
          throw new Error(`cut-grid is not scrollable (${el.scrollHeight} <= ${el.clientHeight})`);
        }
        if (durationSec <= 0) {
          return { frames: 0, avgFps: 0, p50: 0, p95: 0, p99: 0, max: 0, over25ms: 0, over50ms: 0 };
        }
        const frames: number[] = [];
        await new Promise<void>((resolve) => {
          const t0 = performance.now();
          let prev = t0;
          let dir = 1;
          const step = (now: number) => {
            const dt = now - prev;
            frames.push(dt);
            prev = now;
            const maxScroll = el.scrollHeight - el.clientHeight;
            let next = el.scrollTop + dir * speed * (dt / 1000);
            if (next >= maxScroll) {
              next = maxScroll;
              dir = -1;
            }
            if (next <= 0) {
              next = 0;
              dir = 1;
            }
            el.scrollTop = next;
            if (now - t0 < durationSec * 1000) requestAnimationFrame(step);
            else resolve();
          };
          requestAnimationFrame(step);
        });
        el.scrollTop = 0;
        const sorted = frames.slice(1).sort((a, b) => a - b);
        if (sorted.length === 0) {
          return { frames: 0, avgFps: 0, p50: 0, p95: 0, p99: 0, max: 0, over25ms: 0, over50ms: 0 };
        }
        const pct = (q: number): number => {
          const val = sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * q))] ?? 0;
          return Math.round(val * 10) / 10;
        };
        const total = sorted.reduce((a, b) => a + b, 0);
        return {
          frames: sorted.length,
          avgFps: Math.round((sorted.length / total) * 1000 * 10) / 10,
          p50: pct(0.5),
          p95: pct(0.95),
          p99: pct(0.99),
          max: Math.round((sorted[sorted.length - 1] ?? 0) * 10) / 10,
          over25ms: sorted.filter((f) => f > 25).length,
          over50ms: sorted.filter((f) => f > 50).length,
        };
      },
      { durationSec: scrollSec, speed: SCROLL_SPEED_PX_PER_SEC },
    );
    const tScrollEnd = Date.now();
    await sampleFocus();

    const domCellsAfterScroll = await page.locator("[data-testid=cut-cell]").count();
    if (domCellsAfterScroll <= 0 || domCellsAfterScroll >= 120) {
      throw new Error(`expected virtualized DOM cells < 120 after scroll, got ${domCellsAfterScroll}`);
    }

    const tScrollSettleStart = Date.now();
    await sleep(10_000);
    const tScrollSettleEnd = Date.now();
    await sampleFocus();

    // Reorder cuts via UI drag after scrolling back to top, then verify persistence in project.json.
    await page.getByTestId("cut-grid").evaluate((el) => el.scrollTo(0, 0));
    const cell = (index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);
    await cell(0).waitFor({ timeout: 10_000 });
    await cell(3).waitFor({ timeout: 10_000 });

    const beforeOrder = await cutOrder(client);
    await dragCell(page, cell(0), cell(3), "left");
    const afterOrder = await until(
      () => cutOrder(client),
      (order) => order[2] === beforeOrder[0] && order.length === TARGET_CUTS,
      "drag reorder of cut 0 to index 2",
      15_000,
    );
    const diskProject = JSON.parse(await readFile(path.join(projectDir, "project.json"), "utf-8")) as {
      cuts: { id: string }[];
    };
    const diskOrder = diskProject.cuts.map((c) => c.id);
    const reorderPersisted =
      diskOrder.length === afterOrder.length && diskOrder.every((id, idx) => id === afterOrder[idx]);
    if (!reorderPersisted) {
      throw new Error("reordered cut list did not persist to project.json");
    }

    for (const width of gridImageWidths) {
      if (!THUMB_TIERS.has(width)) {
        throw new Error(`unexpected Arrange grid image width w=${width}`);
      }
    }
    trackGridWidths = false;

    // a) Warm thumbnail w=256 (30 cuts x 3 rounds = 90 Image() + .decode() loads).
    const warmTargetIds = afterOrder.slice(100, 130);
    for (const id of warmTargetIds) {
      const res = await fetch(`${endpoint.baseUrl}/img/cut/${encodeURIComponent(id)}?w=256`, {
        headers: { Authorization: `Bearer ${endpoint.token}` },
      });
      if (!res.ok) throw new Error(`warmup failed for ${id}: ${res.status}`);
      await res.arrayBuffer();
    }
    const warmThumbSamplesMs = await page.evaluate(
      async ({ baseUrl, token, ids }) => {
        const times: number[] = [];
        for (let round = 0; round < 3; round++) {
          for (const id of ids) {
            const url = `${baseUrl}/img/cut/${encodeURIComponent(id)}?w=256&token=${encodeURIComponent(token)}`;
            const img = new Image();
            img.decoding = "async";
            const t0 = performance.now();
            img.src = url;
            try {
              await img.decode();
              times.push(performance.now() - t0);
            } finally {
              img.removeAttribute("src");
            }
          }
        }
        return times;
      },
      { baseUrl: endpoint.baseUrl, token: endpoint.token, ids: warmTargetIds },
    );

    // b) Screen-sized zoom w=1024 (--zooms cuts) + 10s settle -> after_zoom memory.
    const zoomIds = Array.from({ length: zooms }, (_, i) => afterOrder[(i * 31) % afterOrder.length]!);
    const tZoomStart = Date.now();
    const zoom1024SamplesMs = await page.evaluate(
      async ({ baseUrl, token, ids }) => {
        const times: number[] = [];
        for (const id of ids) {
          const overlay = document.createElement("div");
          overlay.style.cssText =
            "position:fixed;inset:0;background:rgba(0,0,0,0.9);display:flex;align-items:center;justify-content:center;z-index:9999";
          const img = document.createElement("img");
          img.decoding = "async";
          img.style.cssText = "max-width:100%;max-height:100%;object-fit:contain;display:block";
          overlay.append(img);
          document.body.append(overlay);
          const url = `${baseUrl}/img/cut/${encodeURIComponent(id)}?w=1024&token=${encodeURIComponent(token)}`;
          const t0 = performance.now();
          img.src = url;
          try {
            await img.decode();
            times.push(performance.now() - t0);
            await new Promise((resolve) => setTimeout(resolve, 500));
          } finally {
            img.removeAttribute("src");
            overlay.remove();
          }
          await new Promise((resolve) => setTimeout(resolve, 300));
        }
        return times;
      },
      { baseUrl: endpoint.baseUrl, token: endpoint.token, ids: zoomIds },
    );
    const tZoomEnd = Date.now();
    await sampleFocus();

    const tZoomSettleStart = Date.now();
    await sleep(zooms > 0 ? 10_000 : 1000);
    const tZoomSettleEnd = Date.now();
    await sampleFocus();

    // c) Original w=0 (--zooms cuts) in an isolated helper container.
    const originalW0SamplesMs = await page.evaluate(
      async ({ baseUrl, token, ids }) => {
        const times: number[] = [];
        for (const id of ids) {
          const container = document.createElement("div");
          container.style.cssText =
            "position:fixed;inset:0;overflow:auto;pointer-events:none;opacity:0.01;z-index:9998";
          const img = document.createElement("img");
          img.decoding = "async";
          container.append(img);
          document.body.append(container);
          const url = `${baseUrl}/img/cut/${encodeURIComponent(id)}?w=0&token=${encodeURIComponent(token)}`;
          const t0 = performance.now();
          img.src = url;
          try {
            await img.decode();
            times.push(performance.now() - t0);
          } finally {
            img.removeAttribute("src");
            container.remove();
          }
        }
        return times;
      },
      { baseUrl: endpoint.baseUrl, token: endpoint.token, ids: zoomIds },
    );
    await sampleFocus();

    // Stop sampler cleanly by closing stdin and awaiting exit before closing Electron.
    const samplerExited = new Promise<number | null>((resolve) => {
      if (!sampler || sampler.exitCode !== null) return resolve(sampler?.exitCode ?? null);
      sampler.once("exit", (code) => resolve(code));
    });
    sampler.stdin?.end();
    const exitCode = await Promise.race([
      samplerExited,
      sleep(5000).then(() => {
        sampler?.kill();
        return -1;
      }),
    ]);
    if (exitCode !== 0) {
      throw new Error(`sample_proc_tree.py exited with code ${exitCode}\n${samplerStderr.join("")}`);
    }

    await app.close();
    app = null;
    if (spawnedCorePid !== null) {
      await until(async () => !isAlive(spawnedCorePid!), (dead) => dead, `core pid ${spawnedCorePid} to exit`, 10_000);
    }

    const rawLines = (await readFile(samplesPath, "utf-8"))
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    const procSamples = rawLines.map((line) => JSON.parse(line) as ProcSample);

    const afterLaunch = summarizeWindow(procSamples, tIdleStart + 2500, tIdleEnd);
    const scrollPeak = peakWindow(procSamples, tScrollStart, tScrollEnd);
    const afterScroll = summarizeWindow(procSamples, tScrollSettleStart + 5000, tScrollSettleEnd);
    const zoomPeak = peakWindow(procSamples, tZoomStart, tZoomEnd);
    const afterZoom = summarizeWindow(procSamples, tZoomSettleStart + (zooms > 0 ? 5000 : 0), tZoomSettleEnd);

    const afterScrollGpu = afterScroll.by_process["electron:gpu-process"] ?? { ws_mb: 0, private_mb: 0 };
    const afterZoomGpu = afterZoom.by_process["electron:gpu-process"] ?? { ws_mb: 0, private_mb: 0 };
    const gpuDelta = {
      ws_mb: round1(afterZoomGpu.ws_mb - afterScrollGpu.ws_mb),
      private_mb: round1(afterZoomGpu.private_mb - afterScrollGpu.private_mb),
    };

    const foregroundTreeHit = procSamples.some((s) => s.took_focus);
    const tookFocus = {
      overall: browserWindowFocused || foregroundTreeHit,
      browserWindowFocused,
      foregroundTreeHit,
    };
    const flipbook = flipbookSamples.map(({ t0, t1, ...playback }) => ({
      ...playback,
      sustained: summarizeWindow(procSamples, t0, t1),
      peak: peakWindow(procSamples, t0, t1),
    }));

    const summary = {
      cold: values.cold,
      imagesDir,
      projectDir,
      cuts: TARGET_CUTS,
      dpr,
      scrollSec,
      zooms,
      startupToFirstScreenMs,
      openToFirstScreenMs,
      firstScreenThumbs,
      domCellsInitial: initialDomCells,
      domCellsAfterScroll,
      gridImageWidths: [...gridImageWidths].sort(),
      reorder: {
        verified: true,
        persistedToProjectJson: reorderPersisted,
      },
      scroll: scrollStats as ScrollStats,
      ...(values.flipbook ? { flipbook, fillStripRows } : {}),
      memory: {
        samplesCount: procSamples.length,
        after_launch: afterLaunch,
        scroll_peak: scrollPeak,
        after_scroll: afterScroll,
        zoom_peak: zoomPeak,
        after_zoom: afterZoom,
        gpu_process_delta_after_zoom_vs_after_scroll: gpuDelta,
      },
      latency: {
        warm_thumb_w256: summarizeLatency(warmThumbSamplesMs),
        zoom_w1024: summarizeLatency(zoom1024SamplesMs),
        original_w0: summarizeLatency(originalW0SamplesMs),
      },
      took_focus: tookFocus,
    };

    const formatted = JSON.stringify(summary, null, 2);
    if (outPath) {
      await mkdir(path.dirname(outPath), { recursive: true });
      await writeFile(outPath, `${formatted}\n`, "utf-8");
    }
    console.log(formatted);
    if (tookFocus.overall) {
      throw new Error("benchmark window took focus during run");
    }
    if (values.flipbook && (fillStripRows <= 0 || fillStripRows >= 120 || flipbook.some(({ sustained }) => !sustained.samples))) {
      throw new Error("flipbook measurement missed memory samples or exceeded the virtualized row limit");
    }
    if (values.flipbook && process.platform === "win32") {
      const overBudget = flipbook.some(({ sustained, peak }) =>
        sustained.ws_mb > 1.6 * 1024 || sustained.private_mb > 1.35 * 1024
        || peak.ws_mb > 1.8 * 1024 || peak.private_mb > 1.5 * 1024,
      );
      if (afterLaunch.ws_mb > 0.6 * 1024 || overBudget) {
        throw new Error("flipbook exceeded the Phase 3 Windows memory budget");
      }
    }
  } finally {
    if (sampler && sampler.exitCode === null) {
      sampler.stdin?.end();
      sampler.kill();
    }
    if (app) {
      await app.close().catch(() => undefined);
    }
    if (spawnedCorePid !== null && isAlive(spawnedCorePid)) {
      await until(async () => !isAlive(spawnedCorePid!), (dead) => dead, "core exit cleanup", 5000).catch(() => undefined);
    }
    await rm(electronConfigDir, { recursive: true, force: true, maxRetries: 5 });
    await rm(sampleDir, { recursive: true, force: true, maxRetries: 5 });
    if (tempWorkDir) {
      await rm(tempWorkDir, { recursive: true, force: true, maxRetries: 5 });
    }
  }
}

void run().catch((err: unknown) => {
  console.error(err);
  process.exitCode = 1;
});
