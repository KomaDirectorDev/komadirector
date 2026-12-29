// Real Electron end-to-end test: when the disk is full the core cannot write a finished
// generation's run record. The job must not read as plain success: the Jobs drawer and the Fill strip
// say its results are not saved, the generated files stay, and "Save results again" records and
// attaches them once space is freed, without running the plugin again. Until then "Clear finished"
// keeps these jobs and says so.
//
// The same after Save as: the results go to the folder the project was saved to.
//
// A `sitecustomize.py` on the core's PYTHONPATH makes `komadirector.runs._write_json` raise
// OSError(ENOSPC) while a marker file exists; removing the marker is "freeing space".
// The window stays off screen and never steals focus (KOMADIRECTOR_TEST=1, test/launch.ts).
import { call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, describe, test } from "node:test";
import type { Page } from "playwright-core";
import { clickMenu, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

const SITECUSTOMIZE = `
import errno
import os
from pathlib import Path

_marker = os.environ.get("KOMADIRECTOR_TEST_DISK_FULL_MARKER")

if _marker:
    from komadirector import runs as _runs

    _real_write_json = _runs._write_json
    _marker_path = Path(_marker)

    def _write_json(path, data):
        if _marker_path.exists():
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        return _real_write_json(path, data)

    _runs._write_json = _write_json
`.trimStart();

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

describe("results that could not be saved", () => {
  let shell: Launched | undefined;
  let work: string | undefined;

  afterEach(async () => {
    if (shell) await shell.close().catch(() => undefined);
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    shell = work = undefined;
  });

  /** Starts the app with a core whose run records fail while the returned marker file exists. */
  const start = async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-save-error-")));
    const hookDir = path.join(work, "pyhook");
    await mkdir(hookDir, { recursive: true });
    await writeFile(path.join(hookDir, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    const marker = path.join(work, "disk-full.marker");
    const existing = process.env.PYTHONPATH;
    shell = await launch({
      PYTHONPATH: existing ? `${hookDir}${path.delimiter}${existing}` : hookDir,
      KOMADIRECTOR_TEST_DISK_FULL_MARKER: marker,
    });
    const { app, page } = shell;
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    return { app, page, marker, work, client: followingClient(await getEndpoint(page)) };
  };

  test("a full disk shows 'not saved' in Jobs and Fill, keeps the candidates, and Save results again attaches them", async () => {
    const { app, page, marker, work, client } = await start();
    // A saved project, so quitting asks nothing about an untitled one.
    await call(client.api.POST("/project/create", { body: { folder: path.join(work, "book") } }));
    await page.getByTestId("project-name").filter({ hasText: /^book$/ }).waitFor();

    await clickMenu(app, "workspace.arrange");
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "panel"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    const { folder, project } = await call(client.api.GET("/project"));
    const [c1, c2] = project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);
    const gapRow = page.locator(`[data-testid="gap-row"][data-gap-key="${c1}->${c2}"]`);

    // The disk is full: the plugin makes its candidates, but their run record cannot be written.
    await writeFile(marker, "full", "utf-8");
    await page.getByTestId("workspace-fill").click();
    await page.getByTestId("fill-workspace").waitFor();
    await gapRow.getByTestId("gap-select").click();
    await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
    await page.getByTestId("generate-btn").click();

    // The Fill strip and the Jobs indicator say the results are not saved; no candidate is attached.
    await gapRow.getByTestId("gap-status").filter({ hasText: /^not saved$/ }).waitFor({ timeout: 20_000 });
    // Generate drafts the gap's prompt first: that job's record could not be written either.
    await page.getByTestId("jobs-unsaved").filter({ hasText: "2 not saved" }).waitFor();
    assert.equal(await page.getByTestId("candidate-item").count(), 0);
    const jobs = (await call(client.api.GET("/jobs"))).jobs;
    assert.ok(jobs.every((j) => j.state === "succeeded" && j.saveError), "every job carries its save error");
    const job = jobs.find((j) => j.role === "generate");
    assert.ok(job && job.saveError, "the generate job carries its save error");
    assert.match(job.saveError, /No space left on device/);
    assert.ok(job.outputs.length > 0 && job.outputs.every((out) => existsSync(path.join(folder, out))), "the generated files are kept");
    assert.equal((await client.api.GET("/runs/{run_id}", { params: { path: { run_id: job.id } } })).response.status, 404);

    // The Jobs drawer shows the error and offers to save again, not to generate again.
    await page.getByTestId("jobs-indicator").click();
    const row = page.locator(`[data-testid="job"][data-job-id="${job.id}"]`);
    /** Click a job's "Save results again" in the drawer and return the core's answer. */
    const saveAgain = async (id: string): Promise<{ saveError: string | null }> => {
      const button = page.locator(`[data-testid="job"][data-job-id="${id}"]`).getByTestId("job-save-again");
      await until(() => button.isEnabled(), Boolean, "Save results again to be enabled");
      const [answer] = await Promise.all([page.waitForResponse((r) => r.url().endsWith(`/jobs/${id}/save`)), button.click()]);
      assert.equal(answer.status(), 200);
      return (await answer.json()) as { saveError: string | null };
    };
    await row.getByTestId("job-save-error").filter({ hasText: "No space left on device" }).waitFor();
    assert.equal(await row.getAttribute("data-unsaved"), "true");
    assert.equal(await row.getByTestId("job-retry").count(), 0);

    // Still full: saving again fails again and says so.
    const failedAgain = await saveAgain(job.id);
    assert.ok(failedAgain.saveError, "the answer still carries the save error");
    await row.getByTestId("job-save-error").waitFor();

    // "Clear finished" keeps both jobs, the only way to their results, and says how many.
    const kept = page.getByTestId("jobs-kept-unsaved");
    await page.getByTestId("jobs-clear").click();
    await kept.filter({ hasText: /^Kept 2 finished jobs: their results are not saved\./ }).waitFor();
    assert.equal(await page.getByTestId("job").count(), jobs.length);
    assert.equal((await call(client.api.GET("/jobs"))).jobs.length, jobs.length);

    // Space is freed: Save results again writes the records and attaches the candidates.
    await rm(marker);
    for (const unsaved of jobs) {
      assert.equal((await saveAgain(unsaved.id)).saveError, null);
      await page.locator(`[data-testid="job"][data-job-id="${unsaved.id}"]`).getByTestId("job-save-error").waitFor({ state: "detached", timeout: 15_000 });
    }
    await page.getByTestId("jobs-unsaved").waitFor({ state: "detached" });
    await kept.waitFor({ state: "detached" }); // nothing is unsaved any more
    await page.getByTestId("jobs-indicator").click(); // close the drawer
    await gapRow.getByTestId("gap-status").filter({ hasText: /cand$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("candidate-item").first().waitFor({ timeout: 15_000 });
    const record = await call(client.api.GET("/runs/{run_id}", { params: { path: { run_id: job.id } } }));
    assert.deepEqual(record.outputs, job.outputs);
    const attached = (await call(client.api.GET("/project"))).project.gaps.find((g) => g.after === c1 && g.before === c2);
    assert.deepEqual(attached?.runs[0]?.outputs, job.outputs);
    assert.equal((await call(client.api.GET("/jobs"))).jobs.length, jobs.length, "no plugin ran again");

    // Saved now: they can be cleared like any other job.
    await page.getByTestId("jobs-indicator").click();
    await page.getByTestId("jobs-clear").click();
    await page.getByTestId("jobs-empty").waitFor();
    assert.equal(await kept.count(), 0);
  });

  test("Untitled: after Save as, Save results again saves them in the new folder, as the notice says", async () => {
    const { app, page, marker, work, client } = await start();
    await clickMenu(app, "workspace.arrange");
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "panel"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    const { folder: untitled, project } = await call(client.api.GET("/project"));
    const [c1, c2] = project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);
    await writeFile(marker, "full", "utf-8");
    const input = { cut_a: project.cuts[0]!.src, cut_b: project.cuts[1]!.src, prompt: "hi" };
    const { id } = await call(client.api.POST("/jobs", { body: { pluginId: "generate.fake-blend", input, gap: [c1, c2] } }));
    await page.getByTestId("jobs-unsaved").filter({ hasText: "1 not saved" }).waitFor({ timeout: 20_000 });

    const target = path.join(work, "ep01");
    await stubSaveDialog(app, target);
    await clickMenu(app, "project.saveAs");
    await page.getByTestId("project-name").filter({ hasText: /^ep01$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("save-notice").filter({ hasText: "Open Jobs and choose Save results again." }).waitFor();

    await rm(marker);
    await page.getByTestId("jobs-indicator").click();
    await page.locator(`[data-testid="job"][data-job-id="${id}"]`).getByTestId("job-save-again").click();
    await page.getByTestId("jobs-unsaved").waitFor({ state: "detached", timeout: 15_000 });
    const record = await call(client.api.GET("/runs/{run_id}", { params: { path: { run_id: id } } }));
    assert.ok(record.outputs.length > 0 && record.outputs.every((out) => existsSync(path.join(target, out))));
    assert.ok(existsSync(path.join(target, "runs", `${id}.json`)), "recorded in the new folder");
    assert.equal(existsSync(path.join(untitled, "runs", `${id}.json`)), false, "nothing is written to the original");
    const attached = (await call(client.api.GET("/project"))).project.gaps.find((g) => g.after === c1 && g.before === c2);
    assert.deepEqual(attached?.runs[0]?.outputs, record.outputs);
  });
});
