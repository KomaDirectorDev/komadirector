// a finished render can still be saved after Save as, "Clear finished" and a core restart.
// stars and the negative prompt survive Save as.
import { type CoreClient, call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import type { Page } from "playwright-core";
import { stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { launch } from "./launch.ts";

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

test("finished render can be saved after Save as, Clear finished and core restart", { timeout: 120_000 }, async () => {
  const work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-export-save-")));
  const projectDir = path.join(work, "ep01-project");
  const shell = await launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") });
  try {
    const { app, page } = shell;
    const client = await readyClient(page);

    // Import two cuts on the untitled project, switch to Timeline and render.
    const images = await writeImages(path.join(work, "cuts"), 2, "cut");
    await stubOpenDialog(app, images);
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();

    await page.getByTestId("workspace-timeline").click();
    const panel = page.getByTestId("timeline-export");
    await panel.waitFor();
    await page.getByRole("list", { name: "Main track" }).getByRole("listitem").nth(1).waitFor();
    await panel.getByTestId("export-plugin").locator('option[value="render.fake-gif"]').waitFor({ state: "attached" });
    await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
    const sizes = await panel.getByTestId("export-size").locator("option").allTextContents();
    await panel.getByTestId("export-size").selectOption({ label: sizes.at(-1)! });
    await panel.getByTestId("export-render").click();

    const output = panel.getByTestId("export-output");
    await output.waitFor({ timeout: 30_000 });
    const rel = await output.innerText();
    assert.match(rel, /^runs\/.+\.gif$/);
    const untitledFolder = (await call(client.api.GET("/project"))).folder;
    const gif = await readFile(path.join(untitledFolder, rel));
    assert.equal(gif.subarray(0, 3).toString("ascii"), "GIF");

    // 1. Render -> Save as -> Save video as.
    await stubSaveDialog(app, projectDir);
    await page.getByRole("button", { name: "Save as…" }).click();
    await page.getByTestId("project-name").filter({ hasText: "ep01-project" }).waitFor();

    const afterSaveAs = path.join(work, "videos", "after-save-as.gif");
    await stubSaveDialog(app, afterSaveAs);
    await panel.getByRole("button", { name: "Save video as…" }).click();
    await panel.getByTestId("export-output").filter({ hasText: afterSaveAs }).waitFor({ timeout: 30_000 });
    assert.equal(existsSync(afterSaveAs), true);
    assert.deepEqual(await readFile(afterSaveAs), gif);

    // 2. Clear finished -> Save video as.
    await page.getByTestId("jobs-indicator").click();
    await page.getByTestId("jobs-clear").click();
    await page.getByTestId("jobs-empty").waitFor();
    await page.getByTestId("jobs-indicator").click();

    const afterClear = path.join(work, "videos", "after-clear.gif");
    await stubSaveDialog(app, afterClear);
    await panel.getByRole("button", { name: "Save video as…" }).click();
    await panel.getByTestId("export-output").filter({ hasText: afterClear }).waitFor({ timeout: 30_000 });
    assert.equal(existsSync(afterClear), true);
    assert.deepEqual(await readFile(afterClear), gif);

    // 3. Core restart -> Save video as.
    const corePid = () => app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { corePid(): number | null } }).__komaDirectorTest.corePid());
    const pidBefore = await corePid();
    assert.ok(pidBefore, "core must have a pid");
    await page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<unknown> } };
      await w.komaDirectorShell.invoke("core.restart", null);
    });
    await until(corePid, (pid) => pid !== null && pid !== pidBefore, "a new core process after restart", 30_000);
    await readyClient(page);

    const afterRestart = path.join(work, "videos", "after-restart.gif");
    await stubSaveDialog(app, afterRestart);
    await panel.getByTestId("export-output").waitFor({ timeout: 30_000 });
    await panel.getByRole("button", { name: "Save video as…" }).click();
    await panel.getByTestId("export-output").filter({ hasText: afterRestart }).waitFor({ timeout: 30_000 });
    assert.equal(existsSync(afterRestart), true);
    assert.deepEqual(await readFile(afterRestart), gif);
  } finally {
    await shell.close();
    await rm(work, { recursive: true, force: true, maxRetries: 5 });
  }
});

// "★ Keep" is renderer state that Save as (the same project in a new folder) must not clear,
// and Cleanup must then still keep the starred candidate. Project switches and restarts still clear it; the
// Cleanup confirm says stars last only this session. The negative prompt is project data and is copied.
test("stars and the negative prompt survive Save as, and Cleanup keeps the starred candidate", { timeout: 120_000 }, async () => {
  const work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-keep-save-as-")));
  const projectDir = path.join(work, "ep02-project");
  const shell = await launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") });
  try {
    const { app, page } = shell;
    const client = await readyClient(page);

    // Two cuts on the untitled project, then two candidates for their gap.
    const images = await writeImages(path.join(work, "cuts"), 2, "cut");
    await stubOpenDialog(app, images);
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    const [c1, c2] = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);

    await page.getByTestId("workspace-fill").click();
    await page.getByTestId("fill-workspace").waitFor();
    await page.locator(`[data-testid="gap-row"][data-gap-key="${c1}->${c2}"]`).getByTestId("gap-select").click();
    await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
    if (await page.getByTestId("fill-advanced-settings").isHidden()) await page.getByTestId("fill-advanced-toggle").click();
    await page.getByTestId("generate-count").fill("2");
    await page.getByTestId("generate-seed").fill("304");
    await page.getByTestId("generate-btn").click();
    const items = page.getByTestId("candidate-item");
    await items.nth(1).waitFor({ timeout: 30_000 });
    const [plain, starred] = await Promise.all([items.nth(0).getAttribute("data-path"), items.nth(1).getAttribute("data-path")]);
    assert.ok(plain && starred);

    // Star the second candidate and type a negative prompt.
    const starredItem = page.locator(`[data-testid="candidate-item"][data-path="${starred}"]`);
    await starredItem.click();
    await page.getByTestId("candidate-keep").click();
    await page.getByTestId("candidate-keep").and(page.locator("[aria-pressed=true]")).waitFor();
    await page.getByTestId("gap-negative-prompt").fill("blurry, extra fingers");

    // Fill may have auto-submitted a background gap-classification job on entry; Save as refuses while a job runs.
    await until(
      async () => (await call(client.api.GET("/jobs"))).jobs.filter((j) => j.state === "queued" || j.state === "running").length,
      (n) => n === 0,
      "background jobs to settle before Save as",
      30_000,
    );

    // Save as: the same project in a new folder.
    await stubSaveDialog(app, projectDir);
    await page.getByRole("button", { name: "Save as…" }).click();
    await page.getByTestId("project-name").filter({ hasText: "ep02-project" }).waitFor();
    assert.equal((await call(client.api.GET("/project"))).folder, projectDir);

    // The star and the negative prompt are still there.
    await page.getByTestId("fill-workspace").waitFor();
    await page.locator(`[data-testid="gap-row"][data-gap-key="${c1}->${c2}"]`).getByTestId("gap-select").click();
    await starredItem.click();
    await page.getByTestId("candidate-keep").and(page.locator("[aria-pressed=true]")).waitFor({ timeout: 5_000 });
    assert.equal(await page.getByTestId("candidate-keep").innerText(), "★ Kept");
    assert.equal(await page.getByTestId("gap-negative-prompt").inputValue(), "blurry, extra fingers");

    // The next generation of the gap still carries the negative prompt.
    const submitted = page.waitForRequest((r) => r.method() === "POST" && new URL(r.url()).pathname.endsWith("/jobs"));
    if (await page.getByTestId("fill-advanced-settings").isHidden()) await page.getByTestId("fill-advanced-toggle").click();
    await page.getByTestId("generate-seed").fill("305");
    await page.getByTestId("generate-btn").click();
    const body = (await submitted).postDataJSON() as { input: { negative_prompt?: string } };
    assert.equal(body.input.negative_prompt, "blurry, extra fingers");
    await items.nth(3).waitFor({ timeout: 30_000 });
    await until(
      async () => (await call(client.api.GET("/jobs"))).jobs.filter((j) => j.state === "queued" || j.state === "running").length,
      (n) => n === 0,
      "generation jobs to settle",
      30_000,
    );

    // Cleanup keeps the starred candidate, and its confirm says stars last only this session.
    let confirmText = "";
    page.once("dialog", (dialog) => {
      confirmText = dialog.message();
      void dialog.accept();
    });
    await page.getByRole("button", { name: "Clean up unchosen candidates" }).click();
    await page.getByRole("status").filter({ hasText: /^Removed \d+ candidate files?\.$/ }).waitFor({ timeout: 15_000 });
    assert.match(confirmText, /Stars last only for this session/);
    assert.equal(existsSync(path.join(projectDir, starred)), true, "the starred candidate survives Cleanup after Save as");
    assert.equal(existsSync(path.join(projectDir, plain)), false, "an unstarred candidate is removed");
  } finally {
    await shell.close();
    await rm(work, { recursive: true, force: true, maxRetries: 5 });
  }
});
