// Both paths in docs/wireframes/scenario.html, driven through the real Electron app,
// UI and Python core with fake plugins. Scenario 2 restarts the app and reopens scenario 1's project.
//
// Known gaps: where today's app differs from the scenario, the expected behaviour is written as its
// own test, skipped with the issue that adds it, next to a "today" test that takes the current path so
// the later steps still run. When the issue lands, remove its `skip` and delete the "today" test it
// replaces (each says which). Scenario 2's relaunch reopens the last project in the workspace and gap
// where scenario 1 stopped.
//
// The window is off screen and never focused (KOMADIRECTOR_TEST=1, test/launch.ts); "Show in folder" and
// "Open" are stubbed in the main process so no file manager or player opens.
import { type CoreClient, call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { Locator, Page } from "playwright-core";
import { dropFiles, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

const cell = (page: Page, index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);
const gapRow = (page: Page, after: string, before: string): Locator =>
  page.locator(`[data-testid=gap-row][data-gap-key="${after}->${before}"]`);

async function readyClient(page: Page): Promise<CoreClient> {
  await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
  await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  const endpoint = await page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint?: { baseUrl: string; token: string } } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });
  assert.ok(endpoint, "core endpoint must be ready");
  return followingClient(endpoint);
}

describe("scenario wireframe: first export and return to a saved project", () => {
  let shell: Launched;
  let client: CoreClient;
  let work: string;
  let projectDir: string;
  /** Cut file names (without extension) in the order the scenario expects after step 3. */
  const story = ["scene001", "scene002", "scene003"];
  let chosen: string[] = [];
  let videoPath = "";

  const project = async () => (await call(client.api.GET("/project"))).project;
  const cutNames = async () => (await project()).cuts.map((c) => (c.name ?? "").replace(/\.[^.]+$/, ""));
  const windowTitle = () => shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]?.getTitle() ?? "");
  const hasFocus = () => shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null);
  // Keep app settings across the restart. Each launch still gets a fresh Electron profile.
  const launchScenario = () => launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") });

  before(async () => {
    // realpath resolves Windows 8.3 short paths and macOS /var -> /private/var to match the core's paths.
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-scenario-")));
    projectDir = path.join(work, "ep01-project");
    shell = await launchScenario();
    const { app, page } = shell;
    client = await readyClient(page);
    // "Show in folder" and "Open" record the path instead of starting a file manager or a player.
    await app.evaluate(({ shell: electronShell }) => {
      const g = globalThis as unknown as { __revealed?: string[]; __opened?: string[] };
      g.__revealed = [];
      g.__opened = [];
      electronShell.showItemInFolder = (p: string) => void g.__revealed!.push(p);
      electronShell.openPath = async (p: string) => (g.__opened!.push(p), "");
    });
  });

  after(async () => {
    if (shell) await shell.close();
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  // ---------------------------------------------------------------- 1. Launch
  test("1. launch: an untitled project in the app data folder, with Save as…", async () => {
    const { page } = shell;
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
    await page.getByRole("button", { name: "Save as…" }).waitFor();
    await until(windowTitle, (t) => t === "Untitled — KomaDirector", "window title to name the untitled project");
    const view = await call(client.api.GET("/project"));
    assert.equal(view.untitled, true);
    assert.equal(existsSync(path.join(view.folder, "project.json")), true);
    assert.deepEqual((await call(client.api.GET("/settings"))).recentProjects, [], "untitled projects never join Recent");
    assert.equal(await hasFocus(), false);
  });

  test("1. launch: one blank cut, in Arrange", async () => {
    const { page } = shell;
    assert.equal(await page.getByTestId("workspace-arrange").getAttribute("aria-pressed"), "true");
    await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
    const view = await call(client.api.GET("/project"));
    assert.equal(view.project.cuts.length, 1, "one blank cut");
  });

  // ---------------------------------------------------------------- 2. Bring in cuts
  test("2. bring in cuts: importing replaces the untouched blank cut, says so, and Undo brings it back", async () => {
    const { app, page } = shell;
    // A folder with two images and two files that cannot be read.
    const folder = path.join(work, "replace");
    await writeImages(folder, 2, "replace");
    await writeFile(path.join(folder, "notes.txt"), "not an image");
    await writeFile(path.join(folder, "c013.psd"), "8BPS");
    await stubOpenDialog(app, [folder]);
    await page.getByTestId("import-folder").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    assert.deepEqual(await cutNames(), ["replace001", "replace002"], "the blank cut is gone, not left in front");
    const notice = page.getByTestId("import-notice");
    assert.equal(
      await notice.getByTestId("import-notice-text").textContent(),
      "Imported 2 cuts from replace/ · the blank cut was replaced",
    );
    const skipped = notice.getByTestId("import-skipped");
    assert.match(
      (await skipped.locator("summary").textContent()) ?? "",
      /^2 files could not be read: c013\.psd \(unsupported image format\), notes\.txt \(not an image\)/,
    );
    await skipped.locator("summary").click();
    assert.equal(await skipped.locator("li").count(), 2, "Details lists every skipped file");
    // Undo takes the import back and restores the blank cut, which the next import replaces again.
    await notice.getByTestId("import-undo").click();
    await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
    await notice.waitFor({ state: "detached" });
    const restored = await call(client.api.GET("/project"));
    assert.deepEqual(restored.project.cuts.map((c) => c.id), ["c000"]);
    assert.equal(restored.hasContent, false, "the blank cut is untouched again");
    // Delete it so the next steps start from the scenario's own cuts.
    await call(client.api.POST("/cuts/delete", { body: { ids: ["c000"] } }));
    await page.getByTestId("no-cuts").waitFor();
  });

  test("2. bring in cuts: dropping images on Fill imports them", async () => {
    const { page } = shell;
    await page.getByTestId("workspace-fill").click();
    const dropped = await writeImages(path.join(work, "drop-on-fill"), 1, "fill-drop");
    const before = (await project()).cuts.length;
    await dropFiles(page, dropped);
    await until(async () => (await project()).cuts.length, (n) => n === before + 1, "the drop on Fill to import a cut");
    assert.equal(await page.getByTestId("workspace-arrange").getAttribute("aria-pressed"), "true", "Arrange shows where they went");
    // Delete it again so the next step starts from the scenario's own cuts.
    await call(client.api.POST("/cuts/delete", { body: { ids: (await project()).cuts.map((c) => c.id) } }));
    await page.getByTestId("no-cuts").waitFor();
  });

  test("2. bring in cuts: import images, then drop more on the window", async () => {
    const { app, page } = shell;
    // Out of order on purpose (3 before 2), plus a cut that does not belong: step 3 fixes both.
    const dir = path.join(work, "ep01");
    const [s1, s2, s3] = await writeImages(dir, 3, "scene");
    const [stray] = await writeImages(path.join(work, "other"), 1, "stray");
    await stubOpenDialog(app, [s1!, s3!, stray!]);
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor();
    await dropFiles(page, [s2!]);
    await page.getByTestId("cut-count").filter({ hasText: "4 cuts" }).waitFor();
    assert.deepEqual(await cutNames(), ["scene001", "scene003", "stray001", "scene002"]);
    await cell(page, 3).locator("img").evaluate((img: HTMLImageElement) => img.decode());
  });

  // ---------------------------------------------------------------- 3. Arrange
  test("3. arrange: fix the reading order and delete the stray cut", async () => {
    const { page } = shell;
    // Move scene002 (index 3) two places left with the keyboard. Each key moves from the order the
    // grid shows, so wait for the grid as well as the core before the next key.
    const scene002 = (await project()).cuts[3]!.id;
    const shownAt = (index: number) => cell(page, index).and(page.locator(`[data-cut-id="${scene002}"]`)).waitFor();
    await cell(page, 3).click();
    await page.keyboard.press("Alt+ArrowLeft");
    await until(cutNames, (n) => n[2] === "scene002", "scene002 one place left");
    await shownAt(2);
    await page.keyboard.press("Alt+ArrowLeft");
    await until(cutNames, (n) => n[1] === "scene002", "scene002 two places left");
    await shownAt(1);
    // Delete the stray cut (now last) with the side panel's Delete, confirming the prompt.
    await cell(page, 3).click();
    page.once("dialog", (d) => void d.accept());
    await page.getByTestId("delete").click();
    await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor();
    assert.deepEqual(await cutNames(), story);
  });

  // ---------------------------------------------------------------- 4. Fill
  test("4. fill: prompt, candidates over several seeds, compare, choose two in-betweens", async () => {
    const { page } = shell;
    const [c1, c2] = (await project()).cuts.map((c) => c.id);
    // Arrange's "Fill gaps →" goes to Fill on the first gap with nothing chosen.
    await page.getByTestId("fill-gaps").click();
    await page.getByTestId("fill-workspace").waitFor();
    await gapRow(page, c1!, c2!).and(page.locator("[data-active=true]")).waitFor();
    await page.getByTestId("fill-advanced-toggle").click();

    // Draft the prompt with a prompt plugin.
    await page.getByTestId("prompt-plugin-select").selectOption("prompt.template");
    await page.getByTestId("draft-prompt").click();
    await page.getByTestId("gap-prompt-by").filter({ hasText: "prompt.template@" }).waitFor({ timeout: 20_000 });

    // Three candidates from three seeds; the job queue shows the work.
    await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
    await page.getByTestId("generate-count").fill("3");
    await page.getByTestId("generate-seed").fill("42");
    await page.getByTestId("generate-btn").click();
    await page.getByTestId("jobs-indicator").click();
    await page.locator("[data-testid=job]").first().waitFor({ timeout: 20_000 });
    await page.getByTestId("jobs-indicator").click();
    const items = page.locator("[data-testid=candidate-item]");
    await items.nth(2).waitFor({ timeout: 30_000 });
    assert.equal(await items.count(), 3);

    // Compare, then choose the first and the third, in that order.
    await page.getByTestId("compare-flip").click();
    await page.getByTestId("flip-frame").waitFor();
    await page.getByTestId("compare-side-by-side").click();
    const first = await items.nth(0).getAttribute("data-path");
    const third = await items.nth(2).getAttribute("data-path");
    assert.ok(first && third);
    await items.nth(0).click();
    await page.getByTestId("candidate-accept").click();
    await page.locator(`[data-testid=candidate-item][data-path="${third}"]`).click();
    await page.getByTestId("candidate-accept").click();
    await page.locator("[data-testid=chosen-item]").nth(1).waitFor();
    chosen = [first, third];
    const gap = (await project()).gaps.find((g) => g.after === c1 && g.before === c2);
    assert.deepEqual(gap?.chosen, chosen);
    assert.ok(gap?.prompt.text, "the gap keeps its prompt");
  });

  // ---------------------------------------------------------------- 5. Assistant (optional)
  // The assistant panel is covered with a scripted agent in app/ui/test/e2e/assistant.test.ts.
  test("5. assistant: a dock that stays open beside Jobs", async () => {
    const { page } = shell;
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("jobs-indicator").click();
    assert.equal(await page.getByTestId("assistant-dock").isVisible(), true, "opening Jobs keeps the assistant open");
    await page.getByTestId("jobs-indicator").click();
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-dock").waitFor({ state: "detached" });
  });

  // ---------------------------------------------------------------- 6. Timeline
  test("6. timeline: built on open from the cuts and the chosen in-betweens", async () => {
    const { page } = shell;
    await page.getByTestId("workspace-timeline").click();
    const track = page.getByRole("list", { name: "Main track" }).getByRole("listitem");
    await track.nth(4).waitFor();
    const ids = (await project()).cuts.map((c) => c.id);
    const refs = await track.evaluateAll((els) => els.map((el) => el.getAttribute("data-ref")));
    assert.deepEqual(refs, [ids[0], chosen[0], chosen[1], ids[1], ids[2]]);
    const kinds = await track.evaluateAll((els) => els.map((el) => el.getAttribute("data-kind")));
    assert.deepEqual(kinds, ["cut", "candidate", "candidate", "cut", "cut"]);
    assert.equal((await project()).timeline.length, 5);
    assert.equal((await call(client.api.GET("/project"))).timelineOutOfDate, false);
    assert.equal(await page.getByTestId("timeline-out-of-date").count(), 0);
  });

  // ---------------------------------------------------------------- 7. Export
  test("7. export: render the video, see the file, show it in its folder", async () => {
    const { app, page } = shell;
    const panel = page.getByTestId("timeline-export");
    await panel.waitFor();
    await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
    const sizes = await panel.getByTestId("export-size").locator("option").allTextContents();
    await panel.getByTestId("export-size").selectOption({ label: sizes.at(-1)! });
    await panel.getByTestId("export-render").click();
    const output = panel.getByTestId("export-output");
    await output.waitFor({ timeout: 30_000 });
    assert.equal(await panel.getByTestId("export-job").getAttribute("data-state"), "succeeded");
    const rel = await output.innerText();
    assert.match(rel, /^runs\/.+\.gif$/, "without a chosen destination the video stays in the project's run folder");
    videoPath = path.join((await call(client.api.GET("/project"))).folder, rel);
    const gif = await readFile(videoPath);
    assert.equal(gif.subarray(0, 3).toString("ascii"), "GIF");

    await panel.getByRole("button", { name: "Show in folder" }).click();
    const revealed = await until(
      () => app.evaluate(() => (globalThis as unknown as { __revealed: string[] }).__revealed),
      (paths) => paths.length > 0,
      "Show in folder to reveal the video",
    );
    assert.equal(path.resolve(revealed[0]!), path.resolve(videoPath));
  });

  test("7. export: the video is saved where the user chooses", async () => {
    const { app, page } = shell;
    const target = path.join(work, "videos", "ep01.gif");
    await stubSaveDialog(app, target);
    const panel = page.getByTestId("timeline-export");
    await panel.getByRole("button", { name: "Save video as…" }).click();
    await panel.getByTestId("export-output").filter({ hasText: target }).waitFor({ timeout: 30_000 });
    assert.equal(existsSync(target), true);
    // The untitled project's video is where the user chose, not only in app data.
    assert.deepEqual(await readFile(target), await readFile(videoPath));
    await panel.getByRole("button", { name: "Show in folder" }).click();
    await panel.getByRole("button", { name: "Open", exact: true }).click();
    const handed = await until(
      () =>
        app.evaluate(() => {
          const g = globalThis as unknown as { __revealed: string[]; __opened: string[] };
          return { revealed: [...g.__revealed], opened: [...g.__opened] };
        }),
      (h) => h.revealed.length > 1 && h.opened.length > 0,
      "Show in folder and Open to hand on the saved video",
    );
    assert.deepEqual([path.resolve(handed.revealed.at(-1)!), path.resolve(handed.opened[0]!)], [target, target]);
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 8. Save as
  test("8. save as: the untitled project moves to the chosen folder and joins Recent", async () => {
    const { app, page } = shell;
    const untitledFolder = (await call(client.api.GET("/project"))).folder;
    await stubSaveDialog(app, projectDir);
    await page.getByRole("button", { name: "Save as…" }).click();
    await page.getByTestId("project-name").filter({ hasText: "ep01-project" }).waitFor();
    assert.equal(existsSync(path.join(projectDir, "project.json")), true);
    assert.equal(existsSync(untitledFolder), true, "copy-only Save as keeps the original untitled folder intact");
    assert.equal(existsSync(path.join(untitledFolder, ".komadirector-saved.json")), true, "the original untitled folder is marked saved");
    const view = await call(client.api.GET("/project"));
    assert.equal(view.folder, projectDir);
    assert.equal(view.untitled, false);
    assert.deepEqual(await cutNames(), story, "relative paths keep working after the move");
    const settings = await call(client.api.GET("/settings"));
    assert.ok(settings.recentProjects.some((r) => r.folder === projectDir));
    await until(windowTitle, (t) => t === "ep01-project — KomaDirector", "window title to name the project");
    assert.equal(await page.getByRole("button", { name: "Save as…" }).isDisabled(), true, "a saved project has no Save as");
    assert.equal(await hasFocus(), false);
  });

  describe("scenario 2: reopen a saved project and render again", () => {
    test("1. relaunch: the last project reopens", async () => {
      await shell.close();
      shell = await launchScenario();
      const { page } = shell;
      client = await readyClient(page);

      await page.getByTestId("project-name").filter({ hasText: /^ep01-project$/ }).waitFor();
      const view = await call(client.api.GET("/project"));
      assert.equal(view.folder, projectDir);
      assert.equal(view.untitled, false);
      assert.deepEqual(await cutNames(), story);
      assert.equal(view.project.timeline.length, 5);
      assert.equal(view.timelineOutOfDate, false);
      const settings = await call(client.api.GET("/settings"));
      assert.equal(settings.recentProjects[0]?.folder, projectDir, "the reopened project stays first in Recent");
      assert.equal(settings.values["project.reopenLast"], undefined, "on by default");
      await until(windowTitle, (t) => t === "ep01-project — KomaDirector", "window title to name the reopened project");
      assert.equal(await hasFocus(), false);
    });

    test("2. resume in the workspace and gap where scenario 1 stopped, and remove a saved in-between", async () => {
      const { page } = shell;
      const [c1, c2] = (await project()).cuts.map((c) => c.id);
      // Scenario 1 ended in Timeline with the first gap selected; both are remembered per project.
      await page.getByTestId("workspace-timeline").and(page.locator("[aria-pressed=true]")).waitFor();
      const views = (await call(client.api.GET("/settings"))).values["ui.projectViews"] as Record<string, unknown>;
      assert.deepEqual(views[projectDir], { workspace: "timeline", gap: [c1, c2] });
      await page.getByTestId("workspace-fill").click();
      await gapRow(page, c1!, c2!).and(page.locator("[data-active=true]")).waitFor();
      const items = page.getByTestId("chosen-item");
      await items.nth(1).waitFor();
      const chosenPaths = () => items.evaluateAll((els) => els.map((el) => el.getAttribute("data-path")));
      assert.deepEqual(await chosenPaths(), chosen, "the saved choices come back in the same order");
      await items.first().locator("img").evaluate((img: HTMLImageElement) => img.decode());
      await items.first().getByTestId("chosen-remove").click();
      await items.nth(1).waitFor({ state: "detached" });
      assert.deepEqual(await chosenPaths(), [chosen[1]]);
      assert.equal((await call(client.api.GET("/project"))).timelineOutOfDate, true);
    });

    test("3. Timeline and Export warn until the saved track is rebuilt", async () => {
      const { page } = shell;
      await page.getByTestId("workspace-timeline").click();
      const warning = page.getByTestId("timeline-out-of-date");
      const exportWarning = page.getByTestId("export-out-of-date");
      await warning.waitFor();
      await exportWarning.waitFor();
      const track = page.getByRole("list", { name: "Main track" }).getByRole("listitem");
      const refs = () => track.evaluateAll((els) => els.map((el) => el.getAttribute("data-ref")));
      const ids = (await project()).cuts.map((c) => c.id);
      assert.deepEqual(await refs(), [ids[0], chosen[0], chosen[1], ids[1], ids[2]]);
      await exportWarning.getByRole("button", { name: "Rebuild" }).click();
      await warning.waitFor({ state: "detached" });
      await exportWarning.waitFor({ state: "detached" });
      assert.deepEqual(await refs(), [ids[0], chosen[1], ids[1], ids[2]]);
      assert.equal((await call(client.api.GET("/project"))).timelineOutOfDate, false);
    });

    test("4. export the rebuilt timeline to a second video", async () => {
      const { app, page } = shell;
      const target = path.join(work, "videos", "ep01-revised.gif");
      await stubSaveDialog(app, target);
      const panel = page.getByTestId("timeline-export");
      await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
      const size = panel.getByTestId("export-size");
      await size.selectOption({ label: (await size.locator("option").allTextContents()).at(-1)! });
      await panel.getByTestId("export-render").click();
      await panel.getByTestId("export-output").waitFor({ timeout: 30_000 });
      await panel.getByRole("button", { name: "Save video as…" }).click();
      await panel.getByTestId("export-output").filter({ hasText: target }).waitFor({ timeout: 30_000 });
      assert.equal(await panel.getByTestId("export-job").getAttribute("data-state"), "succeeded");
      const revised = await readFile(target);
      assert.equal(revised.subarray(0, 3).toString("ascii"), "GIF");
      assert.notDeepEqual(revised, await readFile(path.join(work, "videos", "ep01.gif")), "the revised video differs from the first export");
      assert.equal(await hasFocus(), false);
    });

    test("5. new project: New… creates a fresh untitled project in Arrange without asking for a folder", async () => {
      const { app, page } = shell;
      const before = await call(client.api.GET("/project"));
      assert.equal(before.untitled, false);
      const unused = path.join(work, "should-not-open-save-dialog");
      await stubSaveDialog(app, unused);
      await page.getByRole("button", { name: "New…", exact: true }).click();
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await page.getByTestId("save-as").waitFor();
      assert.equal(existsSync(unused), false, "New… must not ask for a folder");
      assert.equal(await page.getByTestId("workspace-arrange").getAttribute("aria-pressed"), "true");
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
      const after = await call(client.api.GET("/project"));
      assert.equal(after.untitled, true);
      assert.equal(after.hasContent, false);
      assert.notEqual(after.session, before.session);
      assert.deepEqual(after.project.cuts.map((c) => c.id), ["c000"]);
      await until(windowTitle, (t) => t === "Untitled — KomaDirector", "window title to name the new untitled project");
      assert.equal(await hasFocus(), false);
    });
  });
});
