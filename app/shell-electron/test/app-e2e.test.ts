// End-to-end tests of the full Electron app: real Electron main + preload + compiled React UI +
// real Python core sidecar. Exercises project create/open/close/recent via native dialogs & menus,
// cut import (file dialog, folder dialog, real DOM file drop via preload webUtils.getPathForFile),
// drag-and-drop reordering (single and multi-select), duplicate, remove, app settings persistence,
// and clean shutdown without focus stealing or orphan core processes.
import { type CoreClient, call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import { dragCut } from "@komadirector/shell-contract/testing/drag";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { Locator, Page, Route } from "playwright-core";
import { clickMenu, dropFiles, hold, isAlive, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, cspViolations, type Launched, launch } from "./launch.ts";

const cell = (page: Page, index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);

describe("electron app E2E (UI + shell + core)", () => {
  let shell: Launched;
  let client: CoreClient;
  let work: string;
  let projectDir: string;
  const imageWidths = new Set<string>();

  async function cutOrder(): Promise<string[]> {
    return (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
  }

  async function windowTitle(): Promise<string> {
    return shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]?.getTitle() ?? "");
  }

  async function hasFocus(): Promise<boolean> {
    return shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null);
  }

  before(async () => {
    // realpath resolves Windows 8.3 short paths and macOS /var -> /private/var to match Python's Path.resolve().
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-app-e2e-")));
    projectDir = path.join(work, "my-manga");
    shell = await launch();
    const { page } = shell;
    page.on("request", (req) => {
      const url = new URL(req.url());
      if (url.pathname.startsWith("/img/")) imageWidths.add(url.searchParams.get("w") ?? "");
    });
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; value: { endpoint?: { baseUrl: string; token: string } } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint, "core endpoint must be ready");
    client = followingClient(endpoint);
  });

  after(async () => {
    const pid = shell ? await corePid(shell.app).catch(() => null) : null;
    if (shell) await shell.close();
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    if (pid !== null) {
      await until(async () => !isAlive(pid), (dead) => dead, `core pid ${pid} to exit`, 10_000);
    }
  });

  test("create project through native save dialog and sync Electron window title", async () => {
    const { app, page } = shell;
    // The app opens on an untitled project; closing it while empty asks nothing.
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
    await until(windowTitle, (t) => t === "Untitled — KomaDirector", "window title to name the untitled project");
    await projectSwitch(page, "close", () => clickMenu(app, "project.close"));
    await page.getByTestId("no-project").waitFor();
    await until(windowTitle, (t) => t === "KomaDirector", "window title reset on close");

    // New project… creates an untitled project at once; Save as… gives it its folder via the native save dialog.
    await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New project…" }).click());
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
    await until(windowTitle, (t) => t === "Untitled — KomaDirector", "window title to name the new untitled project");

    await stubSaveDialog(app, projectDir);
    await page.getByTestId("save-as").click();

    await page.getByTestId("project-name").filter({ hasText: "my-manga" }).waitFor();
    await until(windowTitle, (t) => t === "my-manga — KomaDirector", "window title to reflect project");
    assert.equal(existsSync(path.join(projectDir, "project.json")), true);
    assert.equal(await hasFocus(), false);
  });

  test("import cuts via native file dialog, folder dialog, and real window file drop", async () => {
    const { app, page } = shell;
    await clickMenu(app, "workspace.arrange");
    // A new project starts with one blank cut; the first import replaces it.
    await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();

    // 1) File picker (3 cuts).
    const fileBatch = await writeImages(path.join(work, "files"), 3, "file");
    await stubOpenDialog(app, fileBatch);
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor();

    // Wait for first thumbnail to decode and confirm only thumbnail tiers are requested from the core.
    await cell(page, 0).locator("img").evaluate((img: HTMLImageElement) => img.decode());
    assert.ok(imageWidths.size > 0);
    for (const w of imageWidths) assert.ok(["128", "256", "512"].includes(w), `unexpected image width w=${w}`);

    // 2) Folder picker (2 more cuts -> 5).
    const folderDir = path.join(work, "folder-batch");
    await writeImages(folderDir, 2, "dir");
    await stubOpenDialog(app, [folderDir]);
    await page.getByTestId("import-folder").click();
    await page.getByTestId("cut-count").filter({ hasText: "5 cuts" }).waitFor();

    // 3) Real DOM file drop through Electron preload's webUtils.getPathForFile (1 more cut -> 6).
    const dropBatch = await writeImages(path.join(work, "dropped"), 1, "drop");
    await dropFiles(page, dropBatch);
    await page.getByTestId("cut-count").filter({ hasText: "6 cuts" }).waitFor();
    assert.equal((await cutOrder()).length, 6);
  });

  test("drag-and-drop reorder (single and multi-select), duplicate, remove, and core settings", async () => {
    const { page } = shell;

    // The CI runner has no real screen, so its window can be smaller than on a desktop, and then the grid
    // scrolls during a drag. Name the sizes: a wrong drop cannot be explained without them.
    // Only a 4th cut in the second row, in a grid no higher than about 6 px below its middle, can end up last.
    const sizes = await page.getByTestId("cut-grid").evaluate((el) => {
      const target = el.querySelector('[data-testid=cut-cell][data-index="3"]')!.getBoundingClientRect();
      const first = el.querySelector('[data-testid=cut-cell][data-index="0"]')!.getBoundingClientRect();
      const middle = Math.round(target.top + target.height / 2 - el.getBoundingClientRect().top + el.scrollTop);
      return `window ${innerWidth}x${innerHeight}, grid ${el.clientWidth}x${el.clientHeight}, content height ${el.scrollHeight}, 4th cut in the ${target.top > first.top + 1 ? "second" : "first"} row, its middle at y=${middle}`;
    });
    console.log(`drag-and-drop reorder: ${sizes}`);

    // Single drag: move cut 0 before cut 3.
    const beforeSingle = await cutOrder();
    await dragCut(page, cell(page, 0), cell(page, 3), "left");
    const afterSingle = await until(cutOrder, (o) => o[2] === beforeSingle[0], "single drag reorder");
    assert.deepEqual(afterSingle, [
      beforeSingle[1],
      beforeSingle[2],
      beforeSingle[0],
      beforeSingle[3],
      beforeSingle[4],
      beforeSingle[5],
    ]);

    // Multi-select with Shift and drag cuts 3..4 before cut 1.
    await cell(page, 3).click();
    await cell(page, 4).click({ modifiers: ["Shift"] });
    await page.getByTestId("selected-panel").filter({ hasText: "2 cuts selected" }).waitFor();
    await dragCut(page, cell(page, 3), cell(page, 1), "left");
    const afterMulti = await until(cutOrder, (o) => o[1] === afterSingle[3], "multi-select drag reorder");
    assert.deepEqual(afterMulti, [
      afterSingle[0],
      afterSingle[3],
      afterSingle[4],
      afterSingle[1],
      afterSingle[2],
      afterSingle[5],
    ]);

    // Duplicate cut 0 via the side panel button (6 -> 7).
    await cell(page, 0).click();
    await page.getByTestId("duplicate").click();
    await page.getByTestId("cut-count").filter({ hasText: "7 cuts" }).waitFor();

    // Remove cut 0 with the Delete key after accepting window.confirm (7 -> 6).
    const beforeDelete = await cutOrder();
    page.once("dialog", (d) => void d.accept());
    await cell(page, 0).click();
    await page.keyboard.press("Delete");
    await page.getByTestId("cut-count").filter({ hasText: "6 cuts" }).waitFor();
    assert.deepEqual(await cutOrder(), beforeDelete.slice(1));

    // Thumbnail size persists in core app settings, never in web storage.
    await page.getByTestId("thumb-size").selectOption("large");
    await until(
      async () => (await call(client.api.GET("/settings"))).values["ui.arrange.thumbSize"],
      (v) => v === "large",
      "thumbSize persisted in core settings",
    );
    assert.equal(await page.evaluate(() => localStorage.length), 0);
  });

  test("close and reopen project via application menu, recent projects, and native open dialog", async () => {
    const { app, page } = shell;
    const expectedOrder = await cutOrder();

    // Close via native menu -> NoProject screen with recent entry and reset title.
    await projectSwitch(page, "close", () => clickMenu(app, "project.close"));
    await page.getByTestId("no-project").waitFor();
    await until(windowTitle, (t) => t === "KomaDirector", "window title reset on close");

    // Reopen from Recent Projects list. The answer to Open is held until the core's event has shown the project:
    // on a busy machine it can come that late, and a Close chosen before it is not run.
    const recentBtn = page.locator(".recent button", { hasText: projectDir });
    await recentBtn.waitFor();
    const answer = await hold(page, "**/project/open", "POST", "response");
    try {
      await projectSwitch(page, "open", async () => {
        await recentBtn.click();
        // Only the core's event can show it now. This also fails, after 30 s, when no Open was sent.
        await page.getByTestId("project-name").filter({ hasText: "my-manga" }).waitFor();
        answer.release();
      });
    } finally {
      answer.release();
    }
    await page.getByTestId("cut-count").filter({ hasText: "6 cuts" }).waitFor();
    assert.deepEqual(await cutOrder(), expectedOrder);

    // Close again, then reopen via native menu + stubbed open dialog.
    await projectSwitch(page, "close", () => clickMenu(app, "project.close"));
    await page.getByTestId("no-project").waitFor();
    await stubOpenDialog(app, [projectDir]);
    await projectSwitch(page, "open", () => clickMenu(app, "project.open"));
    await page.getByTestId("project-name").filter({ hasText: "my-manga" }).waitFor();
    await page.getByTestId("cut-count").filter({ hasText: "6 cuts" }).waitFor();
    assert.deepEqual(await cutOrder(), expectedOrder);
    assert.equal(await hasFocus(), false);
  });

  test("the UI runs under its Content-Security-Policy: no violations, no eval, CSP on every response", async () => {
    const { app, page } = shell;
    // Exercise the parts that render plugin data: every plugin's settings form, the Fill workspace, jobs.
    // The panel opens before the plugin list is there: the core may wait 3 s for health checks before it answers, and
    // a test that counted the rows at once opened none. The list is held so that this happens in every run.
    let release = () => {};
    const gate = new Promise<void>((resolve) => { release = resolve; });
    const late = async (route: Route) => {
      await gate;
      await route.continue().catch(() => undefined); // a read started again meanwhile replaced this one
    };
    await page.route("**/plugins", late);
    try {
      await page.reload();
      // A new page starts in Fill and goes back to Arrange once the project's view is read: a click before that
      // changes nothing, and Fill would be gone while the rest of this test still passes.
      await page.locator("[data-testid=workspace-arrange][aria-pressed=true]").waitFor();
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      await page.getByTestId("plugins-indicator").click();
      await page.getByTestId("plugin-panel").getByText("Loading…").waitFor();
    } finally {
      await unrouteAndWait(page, release);
    }
    const plugin = page.locator('[data-testid=plugin][data-plugin-id="generate.fake-blend"]');
    await plugin.getByTestId("plugin-settings-toggle").waitFor();
    // All in one step: a row whose health check fails meanwhile loses its button, and the ones after it move up.
    await page.getByTestId("plugin-settings-toggle").evaluateAll((buttons) => {
      for (const button of buttons) (button as HTMLButtonElement).click();
    });
    assert.equal(await page.getByTestId("fill-workspace").isVisible(), true, "Fill is drawn with the plugin list");
    // Edit a settings value and validate it, so the form's own validation runs too.
    const form = plugin.getByTestId("settings-form");
    await form.locator("input").first().fill("0.5");
    await form.getByTestId("plugin-settings-validate").click();
    await form.getByTestId("settings-valid").waitFor();
    await page.getByTestId("jobs-indicator").click();
    await page.getByTestId("job-drawer").waitFor();
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("cut-count").waitFor();
    assert.deepEqual(await cspViolations(app), []);

    const csp = await page.evaluate(async () => {
      // DevTools evaluation may eval despite the CSP (`allowUnsafeEvalBlockedByCSP`); after
      // a task boundary the code runs as the page's own, which is what the CSP must stop.
      await new Promise((resolve) => setTimeout(resolve, 0));
      let evalBlocked = false;
      try {
        new Function("return 1")();
      } catch {
        evalBlocked = true;
      }
      const [index, asset, missing] = await Promise.all(
        ["komadirector://ui/index.html", document.querySelector<HTMLScriptElement>("script[src]")!.src, "komadirector://ui/nope"].map((u) =>
          fetch(u).then((r) => r.headers.get("content-security-policy")),
        ),
      );
      return { evalBlocked, index, asset, missing };
    });
    assert.equal(csp.evalBlocked, true);
    for (const header of [csp.index, csp.asset, csp.missing]) assert.match(header ?? "", /script-src 'self'(;|$)/);
    // A refused eval throws EvalError and logs nothing; nothing else was refused either.
    assert.deepEqual(await cspViolations(app), []);
  });

  test("second file drop during an in-flight import shows progress, disables buttons, and does not duplicate cuts", async () => {
    const { page } = shell;
    await page.getByTestId("workspace-arrange").click();
    const before = (await cutOrder()).length;

    const batch = await writeImages(path.join(work, "double-drop"), 20, "dd");
    let importPosts = 0;
    let markFirstStarted!: () => void;
    const firstStarted = new Promise<void>((resolve) => {
      markFirstStarted = resolve;
    });
    let releaseFirst!: () => void;
    const gate = new Promise<void>((resolve) => {
      releaseFirst = resolve;
    });

    await page.route("**/cuts/import", async (route) => {
      importPosts += 1;
      if (importPosts === 1) {
        markFirstStarted();
        await gate;
      }
      await route.continue();
    });

    try {
      await dropFiles(page, batch);
      await firstStarted;

      // While the first import is in flight, progress is shown and import buttons are disabled.
      await page.getByTestId("import-progress").waitFor({ timeout: 5_000 });
      assert.equal(await page.getByTestId("import-files").isDisabled(), true);
      assert.equal(await page.getByTestId("import-folder").isDisabled(), true);
      assert.equal(await page.getByTestId("import-zip").isDisabled(), true);
      assert.equal(await page.getByTestId("import-storyboard").isDisabled(), true);

      // A second drop during the active import must be ignored instead of queuing a duplicate import.
      await dropFiles(page, batch);
      await new Promise((r) => setTimeout(r, 150));

      releaseFirst();
      await page.getByTestId("cut-count").filter({ hasText: `${before + 20} cuts` }).waitFor({ timeout: 15_000 });
      await page.getByTestId("import-progress").waitFor({ state: "detached", timeout: 5_000 });
    } finally {
      await unrouteAndWait(page, releaseFirst);
    }

    assert.equal(importPosts, 1, "second drop must not send a second POST /cuts/import");
    assert.equal((await cutOrder()).length, before + 20, "cuts must not be duplicated");
    assert.equal(await page.getByTestId("import-files").isDisabled(), false);
  });

  test("Save as shows progress and disables project buttons while in flight", async () => {
    const { app, page } = shell;
    // Start a fresh untitled project so Save as… is shown.
    await clickMenu(app, "project.new");
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor({ timeout: 10_000 });
    await page.getByTestId("save-as").waitFor({ timeout: 5_000 });

    const saveTarget = path.join(work, "saved-progress-project");
    await stubSaveDialog(app, saveTarget);

    let markStarted!: () => void;
    const started = new Promise<void>((resolve) => {
      markStarted = resolve;
    });
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });

    await page.route("**/project/save-as", async (route) => {
      markStarted();
      await gate;
      await route.continue();
    });

    try {
      await page.getByTestId("save-as").click();
      await started;

      // Progress banner and busy Save as button are shown while Save as is in flight.
      await page.getByTestId("save-as-progress").waitFor({ timeout: 5_000 });
      assert.match((await page.getByTestId("save-as-progress").textContent()) ?? "", /Saving…/);
      assert.equal(await page.getByTestId("save-as").isDisabled(), true);

      release();
      await page.getByTestId("project-name").filter({ hasText: "saved-progress-project" }).waitFor({ timeout: 15_000 });
      await page.getByTestId("save-as-progress").waitFor({ state: "detached", timeout: 5_000 });
      assert.equal(await page.getByTestId("save-as").isDisabled(), true, "a saved project has no Save as");
    } finally {
      await unrouteAndWait(page, release);
    }
  });
});
