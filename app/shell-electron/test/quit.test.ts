// Real Electron end-to-end tests of quitting the app: real main + preload + compiled UI +
// real Python core with the fake plugins.
// 1. Quit with a running job: the page asks first, like a project switch. Then the shell asks the core to shut
//    down instead of killing it, so the job takes the normal cancel path and its run record says cancelled (a hard kill
//    left no record). Restart core in Settings asks the same, after what is not applied.
// 2. Quit while Save as copies the project: the app stays open and says why, the copy finishes, and
//    a later quit closes the app with the project saved.
import { call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import type { BrowserContext, ElectronApplication, Page } from "playwright-core";
import { clickMenu, isAlive, until, writeImages } from "./app-driver.ts";
import { corePid, type Launched, launch } from "./launch.ts";

/** Holds a Save as copy until the release file exists, after writing the paused marker. */
const SITECUSTOMIZE = `
import os
import time
from pathlib import Path

_marker = os.environ.get("KOMADIRECTOR_TEST_SAVE_PAUSED")
_release = os.environ.get("KOMADIRECTOR_TEST_SAVE_RELEASE")

if _marker and _release:
    from komadirector.project import untitled as _untitled

    _real = _untitled.move_or_copy

    def _paused_move_or_copy(*args, **kwargs):
        Path(_marker).write_text("paused", encoding="utf-8")
        deadline = time.monotonic() + 60.0
        while not Path(_release).exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return _real(*args, **kwargs)

    _untitled.move_or_copy = _paused_move_or_copy
`.trimStart();

interface Box {
  message: string;
  buttons?: string[] | undefined;
}

/** Read the current core endpoint from the renderer's shell bridge. */
async function getEndpoint(page: Page): Promise<CoreEndpoint> {
  const endpoint = await page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; value: { endpoint: CoreEndpoint | null } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });
  assert.ok(endpoint, "core endpoint should be available while ready");
  return endpoint;
}

/** Records every message box the main process shows and answers each with `answer`. */
async function recordBoxes(app: ElectronApplication, answer: number): Promise<void> {
  await app.evaluate(({ dialog }, response) => {
    const g = globalThis as unknown as { __boxes: Box[] };
    g.__boxes = [];
    dialog.showMessageBox = (async (...args: unknown[]) => {
      const options = (args.length > 1 ? args[1] : args[0]) as Box;
      g.__boxes.push({ message: options.message, buttons: options.buttons });
      return { response, checkboxChecked: false };
    }) as typeof dialog.showMessageBox;
  }, answer);
}

function boxes(app: ElectronApplication): Promise<Box[]> {
  return app.evaluate(() => (globalThis as unknown as { __boxes: Box[] }).__boxes);
}

/** Quits the app the way the menu does (`app.quit()`), without waiting for it to close. */
async function requestQuit(app: ElectronApplication): Promise<void> {
  await app.evaluate(({ app: electronApp }) => { electronApp.quit(); }).catch(() => undefined);
}

describe("quitting the app", () => {
  const cleanups: (() => Promise<void>)[] = [];
  after(async () => {
    for (const cleanup of cleanups.reverse()) await cleanup().catch(() => undefined);
  });

  async function start(env: Record<string, string> = {}): Promise<{ shell: Launched; work: string; pid: number }> {
    const work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-quit-")));
    const shell = await launch(env);
    let core: number | null = null;
    // Cleanups run last first, so this one waits after the app was closed: a live core would use up the whole wait.
    cleanups.push(async () => {
      const pid = core;
      if (pid !== null) await until(async () => !isAlive(pid), (dead) => dead, `core pid ${pid} to exit`, 15_000);
    });
    cleanups.push(async () => {
      // A test that fails with the copy still held leaves a quit the core refuses.
      await shell.close({ allowForcedExit: true }).catch(() => undefined);
      await rm(work, { recursive: true, force: true, maxRetries: 5 });
    });
    shell.page.on("dialog", () => undefined);
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    const pid = await corePid(shell.app);
    assert.ok(pid, "core pid should be known");
    core = pid;
    return { shell, work, pid };
  }

  /** Shows a new saved project with two cuts, whose gap Fill has classified: no job of the app's own is under way. */
  async function savedProject(shell: Launched, work: string) {
    const { page } = shell;
    const { api } = followingClient(await getEndpoint(page));
    const folder = path.join(work, "project");
    await call(api.POST("/project/create", { body: { folder } }));
    await page.getByTestId("project-name").filter({ hasText: /^project$/ }).waitFor({ timeout: 15_000 });
    await call(api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, "images"), 2, "cut") } }));
    await clickMenu(shell.app, "workspace.fill"); // a project that opens without a gap opens in Arrange, which classifies nothing
    await page.getByTestId("gap-class-by").waitFor({ timeout: 30_000 });
    await until(async () => (await call(api.GET("/jobs"))).jobs, (jobs) => jobs.every((job) => job.state === "succeeded"), "the gap's class");
    await page.locator("[data-testid=jobs-running], [data-testid=jobs-queued]").first().waitFor({ state: "detached" });
    return { api, folder };
  }

  /** Starts a job that takes 10 s for each of `count` images; answers its id. */
  async function startJob(api: ReturnType<typeof followingClient>["api"], count: number): Promise<string> {
    const [a, b] = (await call(api.GET("/project"))).project.cuts;
    assert.ok(a && b);
    const job = await call(api.POST("/jobs", {
      body: { pluginId: "generate.fake-blend", input: { cut_a: a.src, cut_b: b.src, count }, settings: { step_delay_sec: 10 }, useCache: false },
    }));
    return job.id;
  }

  const closeWindow = (app: ElectronApplication) => app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });

  for (const state of ["running", "queued"] as const) {
    test(`quit with a ${state} job: asked first; then the core cancels it and records the run as cancelled`, async () => {
      const { shell, work, pid } = await start();
      const { app, page } = shell;
      const { api, folder } = await savedProject(shell, work);
      if (state === "queued") await call(api.POST("/jobs/pause"));
      const job = await startJob(api, 64); // still under way when the app quits
      const jobState = async () => (await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: job } } }))).state;
      await until(jobState, (actual) => actual === state, `the ${state} job`);
      await page.getByTestId(`jobs-${state}`).filter({ hasText: `1 ${state}` }).waitFor(); // the page decides from its own list
      await recordBoxes(app, 0);

      // Go back: the job and the app go on. A second close while the question is up shows no other.
      const question = page.getByTestId("switch-with-jobs");
      await requestQuit(app);
      await question.filter({ hasText: "1 job is still queued or running" }).filter({ hasText: "Closing the app cancels it." }).waitFor();
      await closeWindow(app);
      await page.waitForTimeout(500);
      assert.equal(await question.count(), 1);
      await question.getByRole("button", { name: "Go back" }).click();
      await question.waitFor({ state: "detached" });
      assert.equal(await jobState(), state);
      assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "the window stays open");
      assert.deepEqual(await boxes(app), [], "no message box");

      await (state === "running" ? requestQuit(app) : closeWindow(app));
      await question.waitFor();
      // Keep the 15 s budget for both processes, independently of Playwright closing its connection.
      const electron = app.process();
      await Promise.all([
        app.waitForEvent("close", { timeout: 30_000 }),
        until(async () => electron.exitCode, (code) => code !== null, "Electron to exit after quit", 15_000),
        until(async () => !isAlive(pid), (dead) => dead, "the core to exit after quit", 15_000),
        question.getByRole("button", { name: "Cancel jobs and continue" }).click().catch(() => undefined), // the page goes away
      ]);

      assert.equal(electron.exitCode, 0);
      // The record a hard kill never wrote: the job was cancelled through the normal path.
      const recordFile = path.join(folder, "runs", `${job}.json`);
      assert.ok(existsSync(recordFile), `run record ${path.basename(recordFile)} should exist after quit`);
      const record = JSON.parse(await readFile(recordFile, "utf-8")) as { state: string; pluginId: string };
      assert.equal(record.state, "cancelled");
      assert.equal(record.pluginId, "generate.fake-blend");
      assert.equal(existsSync(path.join(folder, "runs", job)), false, "the cancelled job's output folder is removed");
    });
  }

  test("a job that ends while the question is up leaves nothing to cancel, and the app is not asked twice", async () => {
    const { shell, work } = await start();
    const { app, page } = shell;
    const { api, folder } = await savedProject(shell, work);
    const job = await startJob(api, 1);
    await page.getByTestId("jobs-running").waitFor();
    await requestQuit(app);
    const question = page.getByTestId("switch-with-jobs");
    await question.filter({ hasText: "1 job is still queued or running" }).waitFor();
    await question.filter({ hasText: "The jobs have ended" }).waitFor({ timeout: 30_000 });
    await Promise.all([
      app.waitForEvent("close", { timeout: 30_000 }),
      question.getByRole("button", { name: "Continue" }).click().catch(() => undefined),
    ]);
    const record = JSON.parse(await readFile(path.join(folder, "runs", `${job}.json`), "utf-8")) as { state: string };
    assert.equal(record.state, "succeeded");
  });

  test("a core that ends while the question is up takes it away, and the app can quit", async () => {
    const { shell, work, pid } = await start();
    const { app, page } = shell;
    const { api } = await savedProject(shell, work);
    await startJob(api, 64);
    await page.getByTestId("jobs-running").waitFor();
    await requestQuit(app);
    const question = page.getByTestId("switch-with-jobs");
    await question.waitFor();
    process.kill(pid, "SIGKILL");
    await question.waitFor({ state: "detached" });
    await quitsWithoutBoxes(app); // whether the core has started again by then or not: the job went with the last one
  });

  test("when the computer shuts down the app quits without the question", async () => {
    const { shell, work } = await start();
    const { app, page } = shell;
    const { api } = await savedProject(shell, work);
    await startJob(api, 64);
    await page.getByTestId("jobs-running").waitFor();
    await app.evaluate(({ powerMonitor }) => { powerMonitor.emit("shutdown"); });
    await quitsWithoutBoxes(app);
  });

  test("Restart core stops for what is not applied, then asks about jobs, and restarts once both are given up", async () => {
    const { shell, work, pid } = await start();
    const { app, page } = shell;
    const { api, folder } = await savedProject(shell, work);
    const packs = path.join(work, "packs");
    await mkdir(packs);
    await page.getByTestId("settings-button").click();
    await page.getByTestId("settings-nav-connections").click();
    await page.locator("#comfyui-packs").fill(packs);
    await page.getByTestId("connections-save").click();
    const restart = page.getByTestId("comfyui-restart");
    await restart.waitFor({ timeout: 15_000 });
    const job = await startJob(api, 64);
    await page.getByTestId("jobs-running").waitFor();

    // The job is asked about; Go back leaves it and the core as they were.
    const question = page.getByTestId("switch-with-jobs");
    await restart.click();
    await question.filter({ hasText: "Restarting the core cancels it." }).waitFor();
    await question.getByRole("button", { name: "Go back" }).click();
    await question.waitFor({ state: "detached" });
    assert.equal((await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: job } } }))).state, "running");

    // Something not applied stops it first, on the screen it is about.
    await page.getByRole("button", { name: "Close settings" }).click();
    await page.getByTestId("intent-card").locator("textarea").first().fill("not applied");
    await page.getByTestId("settings-button").click();
    await restart.click();
    await page.locator("[data-testid=save-notice][data-kind=failed]").filter({ hasText: /^Not applied yet, so not saved: the intent/ }).waitFor();
    await page.getByTestId("settings-dialog").waitFor({ state: "hidden" }); // the notice is not behind Settings
    assert.equal(await question.count(), 0, "one at a time");
    assert.equal(await corePid(app), pid, "the core was not restarted");

    // Asked again, the intent is given up; the job still has its question.
    await page.waitForTimeout(1_100); // `AGAIN_AFTER_MS` in ui/src/frame/leaving.ts
    await page.getByTestId("settings-button").click();
    await restart.click();
    await question.getByRole("button", { name: "Cancel jobs and continue" }).click();
    await until(async () => !isAlive(pid), (dead) => dead, "the core to stop", 20_000);
    await until(() => corePid(app), (now) => now !== null && now !== pid, "a new core", 30_000);
    await page.getByTestId("project-name").filter({ hasText: /^project$/ }).waitFor({ timeout: 30_000 });
    const record = JSON.parse(await readFile(path.join(folder, "runs", `${job}.json`), "utf-8")) as { state: string };
    assert.equal(record.state, "cancelled");
  });

  test("quit during Save as keeps the app open until the copy ends, then quits with the project saved", async () => {
    const hookDir = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-quit-hook-")));
    cleanups.push(() => rm(hookDir, { recursive: true, force: true, maxRetries: 5 }));
    await writeFile(path.join(hookDir, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    const marker = path.join(hookDir, "paused.marker");
    const release = path.join(hookDir, "release.marker");
    const config = path.join(hookDir, "config");
    await mkdir(config);
    const existing = process.env.PYTHONPATH;
    const { shell, work, pid } = await start({
      KOMADIRECTOR_CONFIG_DIR: config,
      PYTHONPATH: existing ? `${hookDir}${path.delimiter}${existing}` : hookDir,
      KOMADIRECTOR_TEST_SAVE_PAUSED: marker,
      KOMADIRECTOR_TEST_SAVE_RELEASE: release,
    });
    const { app, page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
    const endpoint = await getEndpoint(page);
    const { api } = followingClient(endpoint);
    await call(api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, "images"), 2, "cut") } }));
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    const source = (await call(api.GET("/project"))).folder;
    const target = path.join(work, "saved");

    // Answer any box with Cancel (the third button) so nothing proceeds: a close prompt for the
    // untitled project ("Save as… / Don't save / Cancel") would fail the assertions below.
    await recordBoxes(app, 2);
    const saving = call(api.POST("/project/save-as", { body: { folder: source, target } }));
    saving.catch(() => undefined);
    await until(async () => existsSync(marker), (seen) => seen, "Save as to start copying");
    await until(
      () => app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { coreSaving(): boolean } }).__komaDirectorTest.coreSaving()),
      (on) => on,
      "the shell to learn that Save as is in progress",
    );

    await requestQuit(app);
    await until(() => boxes(app), (shown) => shown.length > 0, "the still-saving message");
    await new Promise((r) => setTimeout(r, 500)); // a quit that went through would have closed by now
    const shown = await boxes(app);
    assert.deepEqual(shown.map((b) => b.message), ["The project is still being saved."]);
    assert.ok(isAlive(pid), "the core keeps running during the copy");
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "the window stays open");

    // The copy ends normally, and a quit afterwards closes the app.
    await writeFile(release, "go", "utf-8");
    const saved = await saving;
    assert.equal(path.resolve(saved.folder), path.resolve(target));
    await page.getByTestId("project-name").filter({ hasText: /^saved$/ }).waitFor({ timeout: 15_000 });
    const closed = app.waitForEvent("close", { timeout: 30_000 });
    await requestQuit(app);
    await closed;
    await until(async () => !isAlive(pid), (dead) => dead, "the core to exit", 15_000);
    assert.ok(existsSync(path.join(target, "project.json")), "the project was saved");
    assert.equal(existsSync(source), true, "copy-only Save as keeps the original untitled folder intact");
    assert.equal(existsSync(path.join(source, ".komadirector-saved.json")), true, "the original untitled folder is marked saved");
    assert.equal(existsSync(path.join(config, "save-as.json")), false, "the Save as journal is cleared");
    assert.ok((await readdir(target)).includes("cuts"));
  });
  /** Holds the page's reads of the open project, so the UI keeps showing what it showed; returns the release. */
  async function holdProjectReads(page: Page): Promise<() => Promise<void>> {
    let release = () => {};
    const gate = new Promise<void>((resolve) => { release = resolve; });
    await page.route("**/project", async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      await gate;
      await route.continue().catch(() => undefined); // a read the UI gave up on is already handled
    });
    return () => unrouteAndWait(page, release);
  }

  const coreOpening = (app: ElectronApplication) =>
    app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { coreOpening(): string | null } }).__komaDirectorTest.coreOpening());

  test("second review 1: a quit names the project on screen, so one another client opened meanwhile keeps running", async () => {
    const { shell, work, pid } = await start();
    const { app, page } = shell;
    const { api } = followingClient(await getEndpoint(page));
    await call(api.POST("/project/create", { body: { folder: path.join(work, "shown") } }));
    await page.getByTestId("project-name").filter({ hasText: /^shown$/ }).waitFor({ timeout: 15_000 });
    // The UI still shows "shown" while another client opens "other" and the core announces it to the shell.
    // Before: the quit named the opening announced when it was delivered, so "other" was stopped.
    const releaseReads = await holdProjectReads(page);
    try {
      const other = await call(api.POST("/project/create", { body: { folder: path.join(work, "other") } }));
      await until(() => coreOpening(app), (opening) => opening === other.opening, "the shell to hear of the other project");
      await recordBoxes(app, 0);
      await requestQuit(app);
      await until(() => boxes(app), (shown) => shown.length > 0, "the quit's refusal");
      assert.equal((await boxes(app))[0]?.message, "The app did not quit.");
      assert.ok(isAlive(pid), "the core keeps running");
      assert.equal((await call(api.GET("/project"))).opening, other.opening, "the other project stays open");
    } finally {
      await releaseReads();
    }
  });

  test("second review 1: Restart core in Connections names the project on screen; another one's job keeps running", async () => {
    const { shell, work, pid } = await start();
    const { app, page } = shell;
    const { api } = followingClient(await getEndpoint(page));
    await call(api.POST("/project/create", { body: { folder: path.join(work, "shown") } }));
    await page.getByTestId("project-name").filter({ hasText: /^shown$/ }).waitFor({ timeout: 15_000 });
    // A new workflow-pack folder asks for a core restart.
    const packs = path.join(work, "packs");
    await mkdir(packs);
    await page.getByTestId("settings-button").click();
    await page.getByTestId("settings-nav-connections").click();
    await page.locator("#comfyui-packs").fill(packs);
    await page.getByTestId("connections-save").click();
    await page.getByTestId("comfyui-restart-note").waitFor({ timeout: 15_000 });
    // Another client opens "other" and starts a long job while the UI still shows "shown". Before: the
    // restart named the opening the shell heard of last, and the core cancelled the other project's job.
    const releaseReads = await holdProjectReads(page);
    let jobId: string | undefined;
    try {
      const other = await call(api.POST("/project/create", { body: { folder: path.join(work, "other") } }));
      const imported = await call(api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, "images"), 2, "cut") } }));
      const [a, b] = imported.cuts;
      assert.ok(a && b);
      const job = await call(api.POST("/jobs", { body: {
        pluginId: "generate.fake-blend",
        input: { cut_a: a.src, cut_b: b.src, count: 4 },
        settings: { step_delay_sec: 10 },
      } }));
      jobId = job.id;
      const jobState = async () => (await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } }))).state;
      await until(jobState, (state) => state === "running", "the other project's job to run");
      await until(() => coreOpening(app), (opening) => opening === other.opening, "the shell to hear of the other project");
      await page.getByTestId("comfyui-restart").click();
      await page.getByTestId("comfyui-restart-note").filter({ hasText: /Could not restart the core/ }).waitFor({ timeout: 20_000 });
      assert.equal(await jobState(), "running", "the other project's job is not cancelled");
      assert.equal(await corePid(app), pid, "the core was not restarted");
    } finally {
      await releaseReads();
    }
    if (jobId) await call(api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: jobId } } }));
  });

  test("second review 2: two restarts asked at once wait their turn; neither stops the core during Save as", async () => {
    const hookDir = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-quit-hook-")));
    cleanups.push(() => rm(hookDir, { recursive: true, force: true, maxRetries: 5 }));
    await writeFile(path.join(hookDir, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    const marker = path.join(hookDir, "paused.marker");
    const release = path.join(hookDir, "release.marker");
    const config = path.join(hookDir, "config");
    await mkdir(config);
    const existing = process.env.PYTHONPATH;
    const { shell, work, pid } = await start({
      KOMADIRECTOR_CONFIG_DIR: config,
      PYTHONPATH: existing ? `${hookDir}${path.delimiter}${existing}` : hookDir,
      KOMADIRECTOR_TEST_SAVE_PAUSED: marker,
      KOMADIRECTOR_TEST_SAVE_RELEASE: release,
    });
    const { app, page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
    const { api } = followingClient(await getEndpoint(page));
    await call(api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, "images"), 2, "cut") } }));
    const source = (await call(api.GET("/project"))).folder;
    const saving = call(api.POST("/project/save-as", { body: { folder: source, target: path.join(work, "saved") } }));
    saving.catch(() => undefined);
    await until(async () => existsSync(marker), (seen) => seen, "Save as to start copying");
    // Two restarts at once, as from two windows or two clicks (the recovery form, which names no opening).
    // Before: the second replaced the first one's wait for the core's answer, so the first waited out its
    // grace period and killed the core in the middle of the copy.
    const results = await page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; error?: { message: string } }> } };
      return Promise.all([w.komaDirectorShell.invoke("core.restart", null), w.komaDirectorShell.invoke("core.restart", null)]);
    });
    assert.deepEqual(results.map((r) => r.ok), [false, false], "both restarts are refused while Save as copies");
    for (const r of results) assert.match(r.error?.message ?? "", /Save as/);
    assert.ok(isAlive(pid), "the core keeps running during the copy");
    await writeFile(release, "go", "utf-8");
    await saving;
    assert.equal(await corePid(app), pid);
  });

  /**
   * Holds the GET requests to `url` of the page, or of every window of the context: `arrived` once one waits, `release` lets them all go on. Requests to
   * `ending`, the core about to end, pass: one on its way must not count as the page asking the new core.
   */
  async function holdGets(from: Page | BrowserContext, url: string, ending?: CoreEndpoint): Promise<{ arrived: Promise<void>; release: () => void }> {
    let release = () => {};
    const gate = new Promise<void>((resolve) => { release = resolve; });
    let reached = () => {};
    const arrived = new Promise<void>((resolve) => { reached = resolve; });
    await from.route(url, async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      if (ending && route.request().url().startsWith(`${ending.baseUrl}/`)) return route.fallback();
      reached();
      await gate;
      await route.continue().catch(() => undefined); // the page or its core is gone
    });
    return { arrived, release };
  }

  /** Starts the core again, by a crash (the automatic restart) or as Restart core does, until it announced its project. */
  async function startCoreAgain(shell: Launched, how: "crash" | "restart"): Promise<void> {
    const { app, page } = shell;
    const before = await coreOpening(app);
    assert.ok(before, "the first core announced its opening");
    if (how === "crash") {
      const pid = await corePid(app);
      assert.ok(pid);
      process.kill(pid, "SIGKILL");
    } else {
      const restarted = await page.evaluate(async (opening) => {
        const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: { opening: string }): Promise<{ ok: boolean }> } };
        return (await w.komaDirectorShell.invoke("core.restart", { opening })).ok;
      }, before);
      assert.ok(restarted, "the restart is not refused");
    }
    await until(() => coreOpening(app), (opening) => opening !== null && opening !== before, "the new core's opening", 30_000);
  }

  /** Quits and expects the app to end by itself, with no message box on the way; `asked` runs once it was asked to. */
  async function quitsWithoutBoxes(app: ElectronApplication, asked = () => {}): Promise<void> {
    const electron = app.process();
    await recordBoxes(app, 2);
    await requestQuit(app);
    asked();
    let shown: Box[] = [];
    await until(async () => {
      if (electron.exitCode === null) shown = await boxes(app).catch(() => shown); // the app can end during the read
      return electron.exitCode !== null || shown.length > 0;
    }, Boolean, "the quit to end or be refused", 25_000);
    assert.deepEqual(shown.map((b) => b.message), [], "the quit is not refused and asks nothing");
    assert.equal(electron.exitCode, 0);
  }

  // the page has not said what it shows since the core started again. What it said before is about the
  // core that ended, and "still reading" is not "no project". A held request keeps the page there: no timing.
  for (const { how, url, screen } of [
    // The page waits at the core gate. Before: the quit named the ended core's opening.
    { how: "crash", url: "**/health", screen: "core-gate" },
    // The page shows the top bar and reads the project. Before: it reported no project, and the quit named `none`.
    { how: "restart", url: "**/project", screen: "project-name" },
  ] as const) {
    test(`a quit right after the core started again (${how}) is not refused`, async () => {
      const { shell, work } = await start();
      const { app, page } = shell;
      const { api } = followingClient(await getEndpoint(page));
      await call(api.POST("/project/create", { body: { folder: path.join(work, "shown") } }));
      await page.getByTestId("project-name").filter({ hasText: /^shown$/ }).waitFor({ timeout: 15_000 });
      const held = await holdGets(page, url, await getEndpoint(page));
      try {
        await startCoreAgain(shell, how);
        await held.arrived;
        await page.getByTestId(screen).waitFor();
        await quitsWithoutBoxes(app);
      } finally {
        await unrouteAndWait(page, held.release);
      }
    });
  }

  test("a project another client opened after a core restart, before the page showed any, is not quit", async () => {
    const { shell, work } = await start();
    const { app, page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    const held = await holdGets(page, "**/project", await getEndpoint(page));
    try {
      await startCoreAgain(shell, "restart");
      await held.arrived;
      const { api } = followingClient(await getEndpoint(page)); // the new core's
      const other = await call(api.POST("/project/create", { body: { folder: path.join(work, "other") } }));
      await until(() => coreOpening(app), (opening) => opening === other.opening, "the shell to hear of the other project");
      await recordBoxes(app, 0);
      await requestQuit(app);
      await until(() => boxes(app), (shown) => shown.length > 0, "the quit's refusal");
      assert.deepEqual((await boxes(app)).map((b) => b.message), ["The app did not quit."]);
      assert.equal((await call(api.GET("/project"))).opening, other.opening, "the other project stays open");
    } finally {
      await unrouteAndWait(page, held.release);
    }
  });

  test("a quit right after a core restart still asks about an untitled project", async () => {
    const { shell, work } = await start();
    const { app, page } = shell;
    // A project first shown with two cuts opens in Fill, which has no cut count: show it, then import.
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
    await clickMenu(app, "workspace.arrange");
    const { api } = followingClient(await getEndpoint(page));
    await call(api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, "images"), 2, "cut") } }));
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    const held = await holdGets(page, "**/project", await getEndpoint(page));
    try {
      await startCoreAgain(shell, "restart");
      await held.arrived;
      await recordBoxes(app, 2); // Cancel
      await requestQuit(app);
      // The quit waits for the page to show the project. Before: it was refused without the question.
      held.release();
      await until(() => boxes(app), (shown) => shown.length > 0, "the question about Untitled");
      assert.deepEqual((await boxes(app)).map((b) => b.message), ['Save changes to "Untitled" before closing?']);
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
      assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "Cancel keeps the window");
      await recordBoxes(app, 1); // Don't save, for the quit of the cleanup
    } finally {
      await unrouteAndWait(page, held.release);
    }
  });

  // with the project closed, a quit names no project, so one another client opened meanwhile is not quit.
  // only that first quit is refused. Before, the next one named what the closed window had shown, unless the
  // new page had reported by then.
  for (const reads of [true, false]) {
    test(`one refusal protects another client's project; the next quit ends the app (new page ${reads ? "reads it late": "never reads it"})`, async () => {
      const { shell, work, pid } = await start();
      const { app, page } = shell;
      const { api } = followingClient(await getEndpoint(page));
      await call(api.POST("/project/close"));
      await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
      // "No project" is what the user saw, unlike a page that is still reading. The new window's reads are held too.
      const held = await holdGets(app.context(), "**/project");
      try {
        const other = await call(api.POST("/project/create", { body: { folder: path.join(work, "other") } }));
        await until(() => coreOpening(app), (opening) => opening === other.opening, "the shell to hear of the other project");
        await recordBoxes(app, 0);
        await requestQuit(app);
        await until(() => boxes(app), (shown) => shown.length > 0, "the quit's refusal");
        assert.deepEqual((await boxes(app)).map((b) => b.message), ["The app did not quit."]);
        assert.ok(isAlive(pid), "the core keeps running");
        assert.equal((await call(api.GET("/project"))).opening, other.opening, "the other project stays open");
        await quitsWithoutBoxes(app, () => { if (reads) held.release(); });
      } finally {
        await unrouteAndWait(app.context(), held.release);
      }
    });
  }
});
