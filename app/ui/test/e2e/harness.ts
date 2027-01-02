/**
 * UI tests in a plain browser (app/AGENTS.md, "Tests"): the built UI served by `vite preview`,
 * the mock shell, and a real core with an isolated config folder.
 *
 * Browsers: KOMADIRECTOR_BROWSERS (comma-separated, default "chromium,webkit"). Playwright's browsers
 * must be installed for the pinned playwright-core version (CI: `npm exec -w @komadirector/ui -- playwright-core install`).
 */
import { type CoreClient, call } from "@komadirector/core-client";
import { startOnBrowserPort } from "../../../test/browser-port.ts";
import { followingClient } from "../../../test/current-opening.ts";
import type { UpdateStatus } from "@komadirector/shell-contract";
import { CoreProcess, developmentCore } from "@komadirector/shell-electron/core";
import { copyFile, mkdir, mkdtemp, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { type Browser, type BrowserType, chromium, type Page, webkit } from "playwright-core";
import { PNG } from "pngjs";
import { type PreviewServer, preview } from "vite";
import { PROJECT_VIEWS_KEY, isProjectViews, viewFor } from "../../src/frame/resume-model.ts";

/** Opens the assistant dock without racing against persisted `GET /settings`; waits for it to be saved. */
export { ASSISTANT_DOCK_TIMEOUT_MS, assistantDockSaved, openAssistantDock } from "../../../test/assistant-dock.ts";
/** For a server of the test's own that the page opens: never on a port that browsers refuse. */
export { listenForBrowser } from "../../../test/browser-port.ts";
/** Sends a held request on to the core; tests never call `route.fetch()` itself. */
export { fetchRoute } from "../../../test/fetch-route.ts";
/** For a New, Open or Close chosen in the page: the page can show the next project before the switch is over. */
export { type ProjectSwitch, projectSwitch, watchProjectSwitch } from "../../../test/project-switch.ts";
/** Releases held Playwright route handlers and waits for `unrouteAll({ behavior: "wait" })` with a time limit. */
export { UNROUTE_WAIT_TIMEOUT_MS, unrouteAndWait } from "../../../test/route-cleanup.ts";

const uiDir = path.resolve(import.meta.dirname, "../..");
const coreDir = path.resolve(uiDir, "../../core");

export const BROWSERS: Record<string, BrowserType> = { chromium, webkit };
export const browserNames = (process.env.KOMADIRECTOR_BROWSERS ?? "chromium,webkit").split(",").map((s) => s.trim()).filter(Boolean);

export interface Env {
  origin: string;
  core: CoreProcess;
  client: CoreClient;
  work: string;
  close(): Promise<void>;
}

export interface EnvOptions {
  /** Plugin manifests (`<name>.plugin.json`) to put in the core's user plugin folder, by name. */
  manifests?: Record<string, object>;
  /** Extra environment variables for the core (an empty string hides a variable of this machine). */
  coreEnv?: Record<string, string>;
  /** Start the core as the desktop app does, with an untitled project open. */
  untitled?: boolean;
  /** Restarts of a dead core allowed within a minute, for tests that kill it more often than the default allows. */
  maxRestarts?: number;
}

/** Serves ui/dist and starts a core that allows its origin. The fake plugins are always installed. */
export async function startEnv(options: EnvOptions = {}): Promise<Env> {
  const work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-ui-")));
  let server: PreviewServer | undefined;
  let core: CoreProcess | undefined;
  try {
    const plugins = path.join(work, "config", "plugins");
    await mkdir(plugins, { recursive: true });
    for (const [name, manifest] of Object.entries(options.manifests ?? {})) {
      await writeFile(path.join(plugins, `${name}.plugin.json`), JSON.stringify(manifest));
    }
    server = await startOnBrowserPort(
      () => preview({ root: uiDir, logLevel: "silent", preview: { host: "127.0.0.1", port: 0, strictPort: false } }),
      previewPort,
      closePreviewServer,
    );
    const origin = `http://127.0.0.1:${previewPort(server)}`;
    core = new CoreProcess({
      ...developmentCore(coreDir),
      allowOrigins: [origin],
      untitled: options.untitled ?? false,
      ...(options.maxRestarts !== undefined && { maxRestarts: options.maxRestarts }),
      env: { ...options.coreEnv, KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") },
    });
    const status = await core.start();
    if (!status.endpoint) throw new Error(`core did not start: ${status.message}`);
    const startedServer = server;
    const startedCore = core;
    return {
      origin,
      core: startedCore,
      client: followingClient(status.endpoint),
      work,
      async close() {
        await startedCore.stop();
        await closePreviewServer(startedServer);
        await rm(work, { recursive: true, force: true, maxRetries: 5 });
      },
    };
  } catch (error) {
    if (core) await core.stop().catch((e) => console.warn(`startEnv: core cleanup failed: ${String(e)}`));
    if (server) await closePreviewServer(server).catch((e) => console.warn(`startEnv: server cleanup failed: ${String(e)}`));
    await rm(work, { recursive: true, force: true, maxRetries: 5 }).catch((e) => console.warn(`startEnv: workdir cleanup failed: ${String(e)}`));
    throw error;
  }
}

function previewPort(server: PreviewServer): number {
  const address = server.httpServer.address();
  if (!address || typeof address === "string") throw new Error("preview server has no port");
  return address.port;
}

/** Closes the Vite preview HTTP server, bounded so cleanup never hangs on a stray connection. */
async function closePreviewServer(server: PreviewServer, timeoutMs = 5_000): Promise<void> {
  if ("closeAllConnections" in server.httpServer && typeof server.httpServer.closeAllConnections === "function") {
    server.httpServer.closeAllConnections();
  }
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    await Promise.race([
      new Promise<void>((resolve) => server.httpServer.close(() => resolve())),
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`preview server close timed out after ${timeoutMs} ms`)), timeoutMs);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/** `count` small PNGs named c001.png…, each a different colour, in a new folder. */
export async function writeImages(dir: string, count: number, prefix = "img"): Promise<string[]> {
  await mkdir(dir, { recursive: true });
  const files: string[] = [];
  for (let i = 0; i < count; i++) {
    const png = new PNG({ width: 40, height: 60 });
    const rgb = [(i * 37) % 256, (i * 91) % 256, (i * 151) % 256];
    for (let p = 0; p < 40 * 60; p++) png.data.set([rgb[0]!, rgb[1]!, rgb[2]!, 255], p * 4);
    const file = path.join(dir, `${prefix}${String(i + 1).padStart(3, "0")}.png`);
    await writeFile(file, PNG.sync.write(png));
    files.push(file);
  }
  return files;
}

/** Creates a project with `count` cuts and leaves it open in the core. */
export async function projectWithCuts(env: Env, count: number): Promise<void> {
  const images = path.join(env.work, "images");
  await writeImages(images, count);
  try {
    await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, `project-${Date.now()}`) } }));
    await call(env.client.api.POST("/cuts/import", { body: { folder: images } }));
  } catch (e) {
    // Mostly called in a `before` hook, after which no `afterEach` runs to save the log.
    await saveCoreLogs(env, path.join(FAILURE_DIR, `projectWithCuts-${Date.now()}`));
    throw e;
  }
}

/**
 * Fill classifies the gap it shows with a prompt job when it opens. Wait for the first gap's class
 * and then clear the finished jobs, for tests that start from an empty job list.
 */
export async function settleGapClassification(env: Env, timeoutMs = 30_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const [first] = (await call(env.client.api.GET("/project"))).project.gaps;
    const jobs = (await call(env.client.api.GET("/jobs"))).jobs;
    if (first?.gapClass && jobs.every((j) => j.state !== "queued" && j.state !== "running")) break;
    if (Date.now() > deadline) throw new Error("the first gap was not classified");
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  await call(env.client.api.POST("/jobs/clear"));
}

/**
 * Wait until the gap Fill shows is classified and no job is queued or running, before a test clicks Close,
 * New or Open. Fill classifies by itself; while that job is unfinished the switch asks "Cancel jobs
 * and continue" and stays there, and the test waited 30 s for a project that never closed.
 *
 * `settleGapClassification` is not enough for this: it looks at the project's first gap, not the one shown,
 * and only at the core. The UI decides from its own job list, which hears of the finished job a moment later,
 * so this waits for what the UI shows (`gap-class-by`, the Jobs indicator) as well. It leaves the job list alone.
 */
export async function settleShownGap(env: Env, page: Page, timeoutMs = 30_000): Promise<void> {
  const started = Date.now();
  for (;;) {
    // The class first: it reaches the page after the events of the job that computed it, so a job that is
    // still running is in the UI's list, and in the counts read below, by then.
    const classified = (await page.getByTestId("gap-class-by").count()) > 0;
    const unfinished = (await call(env.client.api.GET("/jobs"))).jobs.filter((j) => j.state === "queued" || j.state === "running");
    const shownBusy = await page.locator("[data-testid=jobs-running], [data-testid=jobs-queued]").count();
    if (classified && unfinished.length === 0 && shownBusy === 0) break;
    if (Date.now() - started > timeoutMs) {
      const jobs = unfinished.map((j) => `${j.pluginId} ${j.state}`).join(", ") || "none";
      throw new Error(`the shown gap did not settle: classified ${classified}, unfinished jobs in the core: ${jobs}, busy in the UI: ${shownBusy > 0}`);
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  console.log(`settleShownGap: gap classified and no job left after ${Date.now() - started} ms`);
}

/**
 * Leaves the app's page for an empty one and returns what loads the app again, as a reload does.
 *
 * For tests that count or hold what a page does from its start. During `page.reload()` the old page goes on
 * reading and opening event streams until the new one replaces it, and on a slow machine the test took those for
 * the new page's. Listen and add routes between the two steps: only the new page is left to cause anything.
 */
export async function leavePage(page: Page): Promise<() => Promise<void>> {
  const url = page.url();
  await page.goto("about:blank");
  return async () => {
    await page.goto(url);
  };
}

/** Workspace tab ids remembered per project in `ui.projectViews`. */
export type WorkspaceId = "arrange" | "fill" | "timeline";

/**
 * Ensures the open project's remembered workspace `workspace` is saved in the core before
 * reloading `page`, then waits after the reload until `useResumeView` restores `workspace`.
 *
 * What the page does before `GET /settings` has answered counts as the user's choice and keeps the
 * remembered view from coming back (`viewSettled`), so a test that needs that view waits here. Pass a
 * workspace that differs from the post-reload default (`fill` when the project has at least 2
 * cuts, `arrange` otherwise) to prove `useResumeView` has run before clicking another workspace.
 *
 * When `workspace` is that default, usually `fill`, its button is already active before the settings are
 * read, so this can return before the restore. A click after such a call can keep the remembered gap away.
 */
export async function reloadSettledWorkspace(
  env: Env,
  page: Page,
  workspace: WorkspaceId,
  options: { beforeReload?: () => Promise<void>; timeoutMs?: number } = {},
): Promise<void> {
  const timeoutMs = options.timeoutMs ?? 10_000;
  const { folder } = await call(env.client.api.GET("/project"));
  const button = page.locator(`[data-testid=workspace-${workspace}]`);
  if ((await button.getAttribute("aria-pressed")) !== "true") {
    await button.click();
  }
  const active = page.locator(`[data-testid=workspace-${workspace}][aria-pressed=true]`);
  await active.waitFor({ timeout: timeoutMs });
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const views: unknown = (await call(env.client.api.GET("/settings"))).values[PROJECT_VIEWS_KEY];
    if (isProjectViews(views) && viewFor(views, folder)?.workspace === workspace) break;
    if (Date.now() > deadline) {
      throw new Error(`the core did not save the ${workspace} workspace for ${folder}`);
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  if (options.beforeReload) await options.beforeReload();
  await page.reload();
  await active.waitFor({ timeout: timeoutMs });
}

export async function cutOrder(env: Env): Promise<string[]> {
  return (await call(env.client.api.GET("/project"))).project.cuts.map((c) => c.id);
}

/** A page with the UI on the mock shell, connected to the test core. */
/** What a page logged: console messages, uncaught errors, crashes and failed requests. */
const pageLogs = new WeakMap<Page, string[]>();
/** The core each page is connected to, for its log when a test fails. */
const pageEnvs = new WeakMap<Page, Env>();

function sanitizeUrl(raw: string): string {
  try {
    const u = new URL(raw);
    u.username = "";
    u.password = "";
    u.search = "";
    u.hash = "";
    if (u.hostname !== "127.0.0.1" && u.hostname !== "localhost") {
      return `${u.protocol}//[redacted-host]${u.pathname}`;
    }
    return u.toString();
  } catch {
    return "[unparseable-url]";
  }
}

function redactLogText(text: string): string {
  return text
    .replace(/([?&](?:token|key|secret|auth)=)[^&\s]+/gi, "$1[redacted]")
    .replace(/(Bearer\s+)[A-Za-z0-9._-]+/gi, "$1[redacted]")
    .replace(/([a-z][a-z0-9+.-]*:\/\/)[^/\s@]+@/gi, "$1[redacted]@");
}

function recordPage(page: Page): void {
  const log: string[] = [];
  pageLogs.set(page, log);
  const add = (line: string) => log.push(`${new Date().toISOString()} ${redactLogText(line)}`);
  page.on("console", (m) => {
    const loc = m.location();
    const where = loc.url ? `${sanitizeUrl(loc.url)}:${loc.lineNumber}` : "(unknown)";
    add(`[console.${m.type()}] ${where}`);
  });
  page.on("pageerror", (e) => add(`[pageerror] ${e.name}: ${e.message}`));
  page.on("crash", () => add("[crash] the page crashed"));
  page.on("requestfailed", (r) => add(`[requestfailed] ${r.method()} ${sanitizeUrl(r.url())}: ${r.failure()?.errorText ?? "?"}`));
}

/** Where failed UI tests leave a screenshot and the page's log (CI uploads it). */
export const FAILURE_DIR = path.join(uiDir, "test-results");

/**
 * Copies the logs the test's core wrote (one per start) to `<base>.core-<n>.log`: an answer such as
 * "unexpected PermissionError in the core; see the core log" says nothing without them. They are the
 * app's own log files, redacted as they are written (docs/logging.md). Never throws: it reports a failure,
 * it must not hide it.
 */
async function saveCoreLogs(env: Env, base: string): Promise<void> {
  const logs = path.join(env.work, "config", "logs");
  try {
    await mkdir(FAILURE_DIR, { recursive: true });
    const names = (await readdir(logs)).filter((name) => /^core-.*\.log/.test(name)).sort();
    for (const [i, name] of names.entries()) await copyFile(path.join(logs, name), `${base}.core-${i + 1}.log`);
  } catch (e) {
    console.warn(`saveCoreLogs: no core log saved: ${String(e)}`);
  }
}

/**
 * An `afterEach` hook: when a test fails, save a screenshot, the page's log and the core's logs, so a
 * failure on a machine we cannot reach (macOS, Windows CI) can be understood from its artifacts.
 */
export function saveOnFailure(getPage: () => Page | undefined, suite: string) {
  return async (t: { name: string }): Promise<void> => {
    const page = getPage();
    // `passed` is set on test contexts by Node 24 but not declared in @types/node yet.
    if ((t as { passed?: boolean }).passed !== false || !page) return;
    const base = path.join(FAILURE_DIR, `${suite}--${t.name}`.replace(/[^\w.-]+/g, "_").slice(0, 150));
    await mkdir(FAILURE_DIR, { recursive: true });
    const lines = [...(pageLogs.get(page) ?? []), `url: ${page.isClosed() ? "(closed)" : sanitizeUrl(page.url())}`];
    await writeFile(`${base}.log`, `${lines.join("\n")}\n`);
    const env = pageEnvs.get(page);
    if (env) await saveCoreLogs(env, base);
    if (!page.isClosed()) await page.screenshot({ path: `${base}.png`, fullPage: true, timeout: 10_000 }).catch(() => undefined);
  };
}

export async function openUi(browser: Browser, env: Env, mock: { secretsAvailable?: boolean; update?: UpdateStatus } = {}): Promise<Page> {
  const context = await browser.newContext({ viewport: { width: 1400, height: 900 } });
  const page = await context.newPage();
  recordPage(page);
  pageEnvs.set(page, env);
  const endpoint = env.client.endpoint;
  await page.addInitScript(({ core, mock }) => {
    (globalThis as { __komaDirectorMock?: unknown }).__komaDirectorMock = { core, ...mock };
  }, { core: endpoint, mock });
  await page.goto(`${env.origin}/`);
  // Wait until the top bar shows what the core has open before a test acts. The project name arrives
  // after the first paint and widens the top bar, moving the workspace buttons; on a loaded machine a
  // click aimed at "Arrange" before that landed on "Fill" (observed in CI).
  const { data } = await env.client.api.GET("/project");
  if (data) {
    const name = data.untitled ? "Untitled" : (data.folder.split(/[\\/]/).filter(Boolean).pop() ?? data.folder);
    await page.getByTestId("project-name").filter({ hasText: name }).waitFor();
  } else {
    await page.getByTestId("project-name").filter({ hasText: "No project" }).waitFor();
  }
  return page;
}
