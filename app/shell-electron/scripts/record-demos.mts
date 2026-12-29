/**
 * Records feature demo videos by driving the real app: the built Electron shell, the compiled React UI and
 * the real Python core with its fake and built-in plugins. Nothing on screen is composited or mocked; the
 * only addition is a small dot that follows Playwright's real mouse so viewers can see where it clicks.
 *
 * One video per feature. Every scenario is checked twice, on screen (the page shows the expected state) and
 * in the core (the project API holds the expected data), and fails when the recording is close to a still
 * image (fewer than MIN_VISIBLE_STATES distinct screenshots at its checkpoints).
 *
 * Usage (after `npm run build` in app/):
 *   npm run demo -w @komadirector/shell-electron -- [--out <dir>] [--only arrange,fill-prompt,...]
 * Linux needs a display: `xvfb-run -a npm run demo -w @komadirector/shell-electron`.
 *
 * Output (<out>, default app/shell-electron/demo-out/, gitignored):
 *   <scenario>.webm              the recording (1400x900, Playwright's screencast)
 *   <scenario>/NN-<label>.png    a screenshot at each checkpoint
 *   results.json                 per scenario: checks, distinct visible states, length, pass/fail
 * The media are not committed (they bloat the history); CI keeps them as a workflow artifact.
 */
import { type CoreClient, call, createCoreClient } from "@komadirector/core-client";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, realpath, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { parseArgs } from "node:util";
import { _electron, type ElectronApplication, type Locator, type Page } from "playwright-core";
import { guardDialogs } from "../../test/native-dialogs.ts";
import { PNG } from "pngjs";

const electronRoot = path.resolve(import.meta.dirname, "..");
const SIZE = { width: 1400, height: 900 };
/** A checkpoint must look different from every earlier one to count as a visible state. */
const MIN_VISIBLE_STATES = 4;
/** Typing speed (ms per character): slow enough to read in the video. */
const TYPE_DELAY = 70;

const { values: args } = parseArgs({
  options: {
    out: { type: "string", default: path.join(electronRoot, "demo-out") },
    only: { type: "string" },
  },
});

// ---------------------------------------------------------------------------------------------------------
// Sample panels: a small sunset story, drawn here so the demo needs no third-party artwork.

const PANEL_W = 360;
const PANEL_H = 480;

interface Panel {
  name: string;
  /** Sun position (0..1 of the panel) and sky colours (top, horizon). */
  sun: [number, number];
  sky: [[number, number, number], [number, number, number]];
}

const PANELS: Panel[] = [
  { name: "panel-1-afternoon", sun: [0.25, 0.22], sky: [[70, 140, 230], [170, 210, 250]] },
  { name: "panel-2-evening", sun: [0.45, 0.4], sky: [[90, 120, 210], [250, 200, 140]] },
  { name: "panel-3-sunset", sun: [0.62, 0.56], sky: [[110, 80, 170], [250, 140, 80]] },
  { name: "panel-4-dusk", sun: [0.8, 0.68], sky: [[40, 40, 100], [200, 90, 90]] },
];

function drawPanel(panel: Panel): Buffer {
  const png = new PNG({ width: PANEL_W, height: PANEL_H });
  const horizon = Math.round(PANEL_H * 0.72);
  const [sx, sy] = [panel.sun[0] * PANEL_W, panel.sun[1] * PANEL_H];
  const radius = 38;
  for (let y = 0; y < PANEL_H; y++) {
    for (let x = 0; x < PANEL_W; x++) {
      let rgb: [number, number, number];
      if (y >= horizon) {
        // Ground with a road that narrows towards the horizon.
        const t = (y - horizon) / (PANEL_H - horizon);
        const half = 12 + t * 110;
        rgb = Math.abs(x - PANEL_W / 2) < half ? [70, 70, 78] : [60 + 30 * t, 110 - 20 * t, 60];
      } else {
        const t = y / horizon;
        const [top, low] = panel.sky;
        rgb = [0, 1, 2].map((i) => top[i]! + (low[i]! - top[i]!) * t) as [number, number, number];
        const d = Math.hypot(x - sx, y - sy);
        if (d < radius) rgb = [255, 220, 120];
        else if (d < radius * 1.8) {
          const glow = 1 - (d - radius) / (radius * 0.8);
          rgb = rgb.map((c, i) => c + ([255, 200, 120][i]! - c) * glow * 0.45) as [number, number, number];
        }
      }
      // Black panel border, as in a comic.
      if (x < 6 || y < 6 || x >= PANEL_W - 6 || y >= PANEL_H - 6) rgb = [20, 20, 20];
      png.data.set([...rgb.map(Math.round), 255], (y * PANEL_W + x) * 4);
    }
  }
  return PNG.sync.write(png);
}

async function writePanels(dir: string): Promise<Record<string, string>> {
  await mkdir(dir, { recursive: true });
  const files: Record<string, string> = {};
  for (const panel of PANELS) {
    const file = path.join(dir, `${panel.name}.png`);
    await writeFile(file, drawPanel(panel));
    files[panel.name] = file;
  }
  return files;
}

// ---------------------------------------------------------------------------------------------------------
// Recording session: one Electron launch per scenario, sharing one config folder (recent projects).

/** Draws a dot where Playwright's mouse is. Real input events only; it never intercepts clicks. */
const CURSOR_SCRIPT = `(() => {
  const install = () => {
    if (document.getElementById("__demo_cursor")) return;
    const dot = document.createElement("div");
    dot.id = "__demo_cursor";
    dot.style.cssText = "position:fixed;left:0;top:0;width:18px;height:18px;margin:-9px 0 0 -9px;border-radius:50%;" +
      "background:rgba(255,90,60,.55);border:2px solid #fff;box-shadow:0 0 4px rgba(0,0,0,.6);pointer-events:none;" +
      "z-index:2147483647;transition:transform .12s;transform:translate(-100px,-100px)";
    document.body.append(dot);
    let x = -100, y = -100;
    const place = (scale) => { dot.style.transform = "translate(" + x + "px," + y + "px) scale(" + scale + ")"; };
    window.addEventListener("mousemove", (e) => { x = e.clientX; y = e.clientY; place(1); }, true);
    window.addEventListener("mousedown", () => place(0.6), true);
    window.addEventListener("mouseup", () => place(1), true);
  };
  if (document.body) install(); else document.addEventListener("DOMContentLoaded", install);
})();`;

interface Check {
  name: string;
  ok: boolean;
  detail?: string;
}

interface ScenarioResult {
  name: string;
  title: string;
  ok: boolean;
  video: string | null;
  seconds: number;
  checkpoints: number;
  visibleStates: number;
  checks: Check[];
  error?: string;
}

class Session {
  readonly checks: Check[] = [];
  private readonly hashes = new Set<string>();
  private shots = 0;
  private mouse = { x: SIZE.width / 2, y: SIZE.height / 2 };

  readonly app: ElectronApplication;
  readonly page: Page;
  readonly client: CoreClient;
  private readonly shotDir: string;

  constructor(app: ElectronApplication, page: Page, client: CoreClient, shotDir: string) {
    this.app = app;
    this.page = page;
    this.client = client;
    this.shotDir = shotDir;
  }

  get visibleStates(): number {
    return this.hashes.size;
  }

  get checkpoints(): number {
    return this.shots;
  }

  /** Keeps the current state on screen long enough to read, and records it as a checkpoint. */
  async hold(label: string, ms = 1500): Promise<void> {
    await this.page.waitForTimeout(250);
    const png = await this.page.screenshot();
    this.hashes.add(createHash("sha1").update(png).digest("hex"));
    this.shots += 1;
    await writeFile(path.join(this.shotDir, `${String(this.shots).padStart(2, "0")}-${label}.png`), png);
    await this.page.waitForTimeout(Math.max(0, ms - 250));
  }

  /** Glides the mouse to the element, then clicks it, so the viewer can follow. */
  async click(target: Locator, options: { modifiers?: ("Shift" | "Control")[] } = {}): Promise<void> {
    await target.scrollIntoViewIfNeeded();
    const box = await target.boundingBox();
    if (!box) throw new Error(`no box for ${target.toString()}`);
    await this.moveTo(box.x + box.width / 2, box.y + box.height / 2);
    await this.page.waitForTimeout(200);
    await target.click(options);
    await this.page.waitForTimeout(300);
  }

  async moveTo(x: number, y: number, steps = 18): Promise<void> {
    await this.page.mouse.move(this.mouse.x, this.mouse.y);
    await this.page.mouse.move(x, y, { steps });
    this.mouse = { x, y };
  }

  async type(target: Locator, text: string): Promise<void> {
    await this.click(target);
    // A cleared number field turns back into 0 ("3" would become "03"), so set numbers in one step.
    if ((await target.getAttribute("type")) === "number") {
      await target.fill(text);
      await this.page.waitForTimeout(300);
      return;
    }
    await target.fill("");
    await target.pressSequentially(text, { delay: TYPE_DELAY });
  }

  async select(target: Locator, value: string): Promise<void> {
    await this.click(target);
    await target.selectOption(value);
    await this.page.waitForTimeout(300);
  }

  check(name: string, ok: boolean, detail?: string): void {
    this.checks.push({ name, ok, ...(detail === undefined ? {} : { detail }) });
    if (!ok) throw new Error(`check failed: ${name}${detail ? ` (${detail})` : ""}`);
  }

  /** Polls the core until `done` holds; a demo that only looks right does not pass. */
  async core<T>(name: string, read: () => Promise<T>, done: (value: T) => boolean, ms = 20_000): Promise<T> {
    const deadline = Date.now() + ms;
    for (;;) {
      const value = await read();
      if (done(value)) {
        this.check(name, true);
        return value;
      }
      if (Date.now() > deadline) {
        this.check(name, false, `last value: ${JSON.stringify(value)}`);
      }
      await new Promise((r) => setTimeout(r, 100));
    }
  }
}

async function stubDialogs(app: ElectronApplication, save: string | null, open: string[] | null): Promise<void> {
  await app.evaluate(
    ({ dialog }, [s, o]) => {
      dialog.showSaveDialog = (async () => ({ canceled: s === null, filePath: s ?? "" })) as typeof dialog.showSaveDialog;
      dialog.showOpenDialog = (async () => ({ canceled: o === null, filePaths: o ?? [] })) as typeof dialog.showOpenDialog;
    },
    [save, open] as const,
  );
}

async function launchRecorded(configDir: string, videoDir: string): Promise<{ app: ElectronApplication; page: Page; client: CoreClient }> {
  const dialogs = await guardDialogs("record-demos");
  const app = await _electron.launch({
    args: [...(process.platform === "linux" ? ["--no-sandbox"] : []), ...dialogs.args, electronRoot],
    env: {
      ...process.env,
      KOMADIRECTOR_TEST: "1",
      KOMADIRECTOR_CONFIG_DIR: configDir,
      // Electron's profile next to the core's settings (never the user's profile).
      KOMADIRECTOR_USER_DATA_DIR: path.join(configDir, "electron-profile"),
      ...dialogs.env,
    } as Record<string, string>,
    recordVideo: { dir: videoDir, size: SIZE },
  });
  dialogs.watch(app.process());
  await app.context().addInitScript(CURSOR_SCRIPT);
  const page = await app.firstWindow();
  await page.setViewportSize(SIZE).catch(() => undefined);
  await page.waitForFunction(() => "komaDirectorShell" in window);
  await page.evaluate(CURSOR_SCRIPT);
  await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
  await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  const endpoint = await page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint?: { baseUrl: string; token: string } } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });
  if (!endpoint) throw new Error("core endpoint not ready");
  return { app, page, client: createCoreClient(endpoint) };
}

// ---------------------------------------------------------------------------------------------------------
// Scenarios (one feature each). They run in order: later ones open the project the first one made.

interface Context {
  projectDir: string;
  panels: Record<string, string>;
}

interface Scenario {
  name: string;
  title: string;
  run(s: Session, ctx: Context): Promise<void>;
}

const project = async (s: Session) => (await call(s.client.api.GET("/project"))).project;
/** Cut names without the file extension (the core keeps the source file name). */
const cutNames = async (s: Session) => (await project(s)).cuts.map((c) => (c.name ?? "").replace(/\.[^.]+$/, ""));
const gapRow = (page: Page, key: string): Locator => page.locator(`[data-testid=gap-row][data-gap-key="${key}"]`);

async function openProject(s: Session, ctx: Context): Promise<void> {
  await s.page.getByTestId("no-project").waitFor();
  await s.hold("start", 800);
  await s.click(s.page.locator(".recent button", { hasText: ctx.projectDir }).first());
  await s.page.getByTestId("project-name").filter({ hasText: path.basename(ctx.projectDir) }).waitFor();
}

/** The keys of the gaps between adjacent cuts, in project order. */
async function gapKeys(s: Session): Promise<string[]> {
  const ids = (await project(s)).cuts.map((c) => c.id);
  return ids.slice(1).map((id, i) => `${ids[i]}->${id}`);
}

const SCENARIOS: Scenario[] = [
  {
    name: "arrange",
    title: "Create a project, import cuts and fix their order by dragging",
    async run(s, ctx) {
      const { page } = s;
      await page.getByTestId("no-project").waitFor();
      await s.hold("no-project");

      await stubDialogs(s.app, ctx.projectDir, null);
      await s.click(page.getByRole("button", { name: "New project…" }));
      await page.getByTestId("project-name").filter({ hasText: path.basename(ctx.projectDir) }).waitFor();
      await s.click(page.getByTestId("workspace-arrange"));
      await page.getByTestId("no-cuts").waitFor();
      await s.hold("empty-project");

      // The panels arrive out of order (2 and 3 swapped), as from a badly numbered folder.
      const { panels } = ctx;
      const order = ["panel-1-afternoon", "panel-3-sunset", "panel-2-evening", "panel-4-dusk"];
      await stubDialogs(s.app, null, order.map((n) => panels[n]!));
      await s.click(page.getByTestId("import-files"));
      await page.getByTestId("cut-count").filter({ hasText: "4 cuts" }).waitFor();
      await page.locator("[data-testid=cut-cell] img").last().evaluate((img: HTMLImageElement) => img.decode());
      await s.core("core has the 4 imported cuts in import order", () => cutNames(s), (n) => n.join() === order.join());
      await s.hold("imported", 2200);

      // Drag panel 2 (index 2) before panel 3 (index 1).
      const cell = (i: number) => page.locator(`[data-testid=cut-cell][data-index="${i}"]`);
      const a = (await cell(2).boundingBox())!;
      const b = (await cell(1).boundingBox())!;
      await s.moveTo(a.x + a.width / 2, a.y + a.height / 2);
      await page.waitForTimeout(300);
      await page.mouse.down();
      await s.moveTo(a.x + a.width / 2 + 12, a.y + a.height / 2, 4);
      await s.moveTo(b.x + b.width * 0.2, b.y + b.height / 2, 30);
      await page.locator("[data-testid=drop-line]").waitFor();
      await s.hold("dragging", 1200);
      await page.mouse.up();
      await page.locator("[data-testid=drop-line]").waitFor({ state: "detached" });
      const fixed = ["panel-1-afternoon", "panel-2-evening", "panel-3-sunset", "panel-4-dusk"];
      await s.core("core order is fixed after the drag", () => cutNames(s), (n) => n.join() === fixed.join());
      await s.hold("reordered", 2200);

      await s.select(page.getByTestId("thumb-size"), "large");
      await s.core(
        "thumbnail size is saved in the core's app settings",
        async () => (await call(s.client.api.GET("/settings"))).values["ui.arrange.thumbSize"],
        (v) => v === "large",
      );
      await s.hold("large-thumbnails", 2000);
    },
  },
  {
    name: "fill-prompt",
    title: "Draft a gap prompt with a prompt plugin, then edit it by hand",
    async run(s, ctx) {
      const { page } = s;
      await openProject(s, ctx);
      await s.click(page.getByTestId("workspace-fill"));
      await page.getByTestId("fill-workspace").waitFor();
      const [first] = await gapKeys(s);
      await s.click(gapRow(page, first!));
      await s.hold("fill-workspace", 2000);

      await s.select(page.getByTestId("prompt-plugin-select"), "prompt.template");
      await s.click(page.getByTestId("draft-prompt"));
      await page.getByTestId("gap-prompt-by").filter({ hasText: "prompt.template@" }).waitFor({ timeout: 20_000 });
      const [after, before] = first!.split("->");
      const gap = async () => (await project(s)).gaps.find((g) => g.after === after && g.before === before);
      await s.core("core stores the drafted prompt with its plugin", gap, (g) => !!g?.prompt.text && !!g.prompt.by?.startsWith("prompt.template@"));
      await s.hold("drafted", 2500);

      const text = "The sun sinks lower over the same road; warm light, long shadows, same camera.";
      await s.type(page.getByTestId("gap-prompt"), text);
      await s.click(page.getByTestId("save-prompt"));
      await page.getByTestId("gap-prompt-by").filter({ hasText: "manual" }).waitFor();
      await s.core("core stores the manual prompt", gap, (g) => g?.prompt.text === text && g.prompt.by === null);
      await s.hold("edited", 2500);
    },
  },
  {
    name: "fill-generate",
    title: "Generate candidates, compare them, and choose an ordered sequence",
    async run(s, ctx) {
      const { page } = s;
      await openProject(s, ctx);
      await s.click(page.getByTestId("workspace-fill"));
      await page.getByTestId("fill-workspace").waitFor();
      const [first] = await gapKeys(s);
      await s.click(gapRow(page, first!));
      await s.hold("gap", 1200);

      await s.select(page.getByTestId("generate-plugin-select"), "generate.fake-blend");
      await s.type(page.getByTestId("generate-count"), "3");
      await s.type(page.getByTestId("generate-seed"), "42");
      await s.type(page.locator("#plugin-settings-generate_fake-blend_step_delay_sec"), "0.8");
      await s.hold("settings", 1200);

      await s.click(page.getByTestId("jobs-indicator"));
      await s.click(page.getByTestId("generate-btn"));
      await page.locator("[data-testid=job][data-state=running]").first().waitFor({ timeout: 20_000 });
      await s.hold("job-running", 1500);
      await page.locator("[data-testid=candidate-item]").nth(2).waitFor({ timeout: 30_000 });
      await s.click(page.getByTestId("jobs-indicator"));
      await s.hold("candidates", 2000);

      await s.click(page.getByTestId("compare-flip"));
      await s.click(page.getByTestId("flip-a"));
      await s.hold("flip-a", 1000);
      await s.click(page.getByTestId("flip-candidate"));
      await s.hold("flip-candidate", 1000);
      await s.click(page.getByTestId("compare-onion"));
      const slider = page.getByTestId("onion-opacity");
      const box = (await slider.boundingBox())!;
      await s.moveTo(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await s.moveTo(box.x + box.width * 0.15, box.y + box.height / 2, 25);
      await s.moveTo(box.x + box.width * 0.85, box.y + box.height / 2, 40);
      await page.mouse.up();
      await s.hold("onion", 1500);
      await s.click(page.getByTestId("compare-side-by-side"));

      const item = (i: number) => page.locator("[data-testid=candidate-item]").nth(i);
      const paths = await Promise.all([0, 1, 2].map((i) => item(i).getAttribute("data-path")));
      await s.click(item(0));
      await s.click(page.getByTestId("candidate-accept"));
      await s.click(item(1));
      await s.click(page.getByTestId("candidate-discard"));
      await page.locator(`[data-testid=candidate-item][data-path="${paths[1]}"]`).waitFor({ state: "detached" });
      await s.click(page.locator(`[data-testid=candidate-item][data-path="${paths[2]}"]`));
      await s.click(page.getByTestId("candidate-accept"));
      await page.locator("[data-testid=chosen-item]").nth(1).waitFor();
      await s.hold("chosen", 1800);
      await s.click(page.locator("[data-testid=chosen-item]").nth(1).getByTestId("chosen-move-left"));

      const [after, before] = first!.split("->");
      const gap = async () => (await project(s)).gaps.find((g) => g.after === after && g.before === before);
      const g = await s.core("core keeps the chosen order [3rd, 1st]", gap, (x) => JSON.stringify(x?.chosen) === JSON.stringify([paths[2], paths[0]]));
      const run = g?.runs[0];
      // Discard deletes the candidate from the run's outputs too, so 2 of the 3 remain.
      s.check(
        "the run is recorded with plugin, seed, settings and the kept outputs",
        !!run &&
          run.plugin.startsWith("generate.fake-blend") &&
          run.seed === 42 &&
          run.settings["step_delay_sec"] === 0.8 &&
          JSON.stringify(run.outputs) === JSON.stringify([paths[0], paths[2]]),
        JSON.stringify(run),
      );
      await s.hold("reordered", 2500);
    },
  },
  {
    name: "fill-batch",
    title: "Generate candidates for several gaps at once and watch the job queue",
    async run(s, ctx) {
      const { page } = s;
      await openProject(s, ctx);
      await s.click(page.getByTestId("workspace-fill"));
      await page.getByTestId("fill-workspace").waitFor();
      const keys = await gapKeys(s);
      const rest = keys.slice(1);
      await s.click(gapRow(page, keys[0]!));
      await s.hold("fill", 1200);

      for (const key of rest) await s.click(gapRow(page, key).getByTestId("gap-batch-check"));
      await page.getByTestId("batch-generate-btn").filter({ hasText: `Generate ${rest.length} selected gaps` }).waitFor();
      await s.select(page.getByTestId("generate-plugin-select"), "generate.fake-blend");
      await s.type(page.getByTestId("generate-count"), "2");
      await s.type(page.locator("#plugin-settings-generate_fake-blend_step_delay_sec"), "0.8");
      await s.hold("batch-selected", 1500);

      await s.click(page.getByTestId("jobs-indicator"));
      await s.click(page.getByTestId("batch-generate-btn"));
      await page.getByTestId("jobs-queued").waitFor({ timeout: 20_000 });
      await s.hold("queued", 1500);
      for (const key of rest) {
        await gapRow(page, key).getByTestId("gap-status").filter({ hasText: "2 cand" }).waitFor({ timeout: 40_000 });
      }
      await s.hold("done", 2000);

      for (const key of rest) {
        const [after, before] = key.split("->");
        await s.core(
          `core records a 2-candidate run for ${key}`,
          async () => (await project(s)).gaps.find((g) => g.after === after && g.before === before),
          (g) => g?.runs[0]?.outputs.length === 2,
        );
      }
      await s.click(page.getByTestId("jobs-indicator"));
      await s.click(gapRow(page, rest.at(-1)!));
      await s.hold("last-gap", 2500);
    },
  },
];

// ---------------------------------------------------------------------------------------------------------

async function main(): Promise<void> {
  const out = path.resolve(args.out!);
  const only = args.only ? new Set(args.only.split(",").map((x) => x.trim())) : null;
  const unknown = only ? [...only].filter((n) => !SCENARIOS.some((x) => x.name === n)) : [];
  if (unknown.length) throw new Error(`unknown scenario(s): ${unknown.join(", ")}`);
  await rm(out, { recursive: true, force: true });
  await mkdir(out, { recursive: true });

  // realpath: Windows 8.3 short names and macOS /private/var, to match the paths the core reports.
  const work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-demo-")));
  const ctx: Context = { projectDir: path.join(work, "sunset-walk"), panels: await writePanels(path.join(work, "panels")) };
  const configDir = path.join(work, "config");
  const results: ScenarioResult[] = [];

  try {
    for (const scenario of SCENARIOS) {
      // Later scenarios need the project; "arrange" makes it, so it always runs.
      if (only && !only.has(scenario.name) && scenario.name !== "arrange") continue;
      const shotDir = path.join(out, scenario.name);
      const videoDir = path.join(work, "video", scenario.name);
      await mkdir(shotDir, { recursive: true });
      const started = Date.now();
      const result: ScenarioResult = { name: scenario.name, title: scenario.title, ok: false, video: null, seconds: 0, checkpoints: 0, visibleStates: 0, checks: [] };
      results.push(result);
      console.log(`▶ ${scenario.name}: ${scenario.title}`);
      let session: Session | null = null;
      let app: ElectronApplication | null = null;
      try {
        const launched = await launchRecorded(configDir, videoDir);
        app = launched.app;
        session = new Session(launched.app, launched.page, launched.client, shotDir);
        await scenario.run(session, ctx);
        if (session.visibleStates < MIN_VISIBLE_STATES) {
          session.check(`at least ${MIN_VISIBLE_STATES} visible states`, false, `${session.visibleStates}`);
        }
        result.ok = true;
      } catch (error) {
        result.error = error instanceof Error ? error.message : String(error);
        if (session) await session.page.screenshot({ path: path.join(shotDir, "failure.png") }).catch(() => undefined);
      } finally {
        const video = session?.page.video();
        await app?.close().catch(() => undefined);
        if (video) {
          const target = path.join(out, `${scenario.name}.webm`);
          await rename(await video.path(), target).catch(async () => video.saveAs(target));
          result.video = path.basename(target);
        }
        if (session) {
          result.checks = session.checks;
          result.checkpoints = session.checkpoints;
          result.visibleStates = session.visibleStates;
        }
        result.seconds = Math.round((Date.now() - started) / 100) / 10;
      }
      console.log(`  ${result.ok ? "ok" : "FAILED"} · ${result.visibleStates} visible states · ${result.checks.length} checks · ${result.seconds}s${result.error ? ` · ${result.error}` : ""}`);
      if (!result.ok && scenario.name === "arrange") break;
    }
  } finally {
    await writeFile(path.join(out, "results.json"), `${JSON.stringify({ size: SIZE, minVisibleStates: MIN_VISIBLE_STATES, scenarios: results }, null, 2)}\n`);
    await rm(work, { recursive: true, force: true, maxRetries: 5 });
  }
  console.log(`results: ${path.join(out, "results.json")}`);
  if (results.some((r) => !r.ok)) process.exitCode = 1;
}

await main();
