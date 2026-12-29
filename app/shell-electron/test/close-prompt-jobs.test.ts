// Closing the window over an untitled project with a job under way: real Electron main + preload + UI + core.
// Save as in the native question used to fail with "Finish or cancel queued and running jobs before Save as.".
// Now the question names the jobs; choosing Save as and a folder cancels them, waits, saves and closes. A job that
// starts while the question is up is asked about, and nothing is cancelled before that. When a job ends meanwhile and
// its results cannot be saved, the project is saved but the window stays, so they are not lost with the core.
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";
import { followingClient } from "../../test/current-opening.ts";
import { clickMenu, isAlive, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, type Launched, launch } from "./launch.ts";

/** Makes the core fail to write run records while the marker file exists, as on a full disk (like save-error.test.ts). */
const SITECUSTOMIZE = `
import errno
import os
from pathlib import Path

_marker = os.environ.get("KOMADIRECTOR_TEST_DISK_FULL_MARKER")

if _marker:
    from komadirector import runs as _runs

    _real_write_json = _runs._write_json

    def _write_json(path, data):
        if Path(_marker).exists():
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        return _real_write_json(path, data)

    _runs._write_json = _write_json
`.trimStart();

interface Box {
  type?: string | undefined;
  message: string;
  detail?: string | undefined;
  buttons?: string[] | undefined;
}
/** The question shown is held until `__answer` is called, so the test can act while it is up. */
interface HeldBoxes {
  __boxes: Box[];
  __answer: ((response: number) => void) | null;
}

describe("close prompt with jobs under way", () => {
  let shell: Launched;
  let work: string;
  let pid: number | null = null;
  let marker: string;
  let api: ReturnType<typeof followingClient>["api"];

  beforeEach(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-close-jobs-")));
    const hookDir = path.join(work, "pyhook");
    await mkdir(hookDir);
    await writeFile(path.join(hookDir, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    marker = path.join(work, "disk-full.marker");
    const existing = process.env.PYTHONPATH;
    shell = await launch({
      PYTHONPATH: existing ? `${hookDir}${path.delimiter}${existing}` : hookDir,
      KOMADIRECTOR_TEST_DISK_FULL_MARKER: marker,
    });
    const { app, page } = shell;
    page.on("dialog", () => undefined); // Electron answers the page's beforeunload with the shell's question
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
    pid = await corePid(app);
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint, "the core's endpoint is known while it is ready");
    api = followingClient(endpoint).api;
    await clickMenu(app, "workspace.arrange");
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "cut"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    await app.evaluate(({ dialog }) => {
      const g = globalThis as unknown as HeldBoxes;
      g.__boxes = [];
      g.__answer = null;
      dialog.showMessageBox = ((...args: unknown[]) => {
        const options = (args.length > 1 ? args[1] : args[0]) as Box;
        g.__boxes.push({ type: options.type, message: options.message, detail: options.detail, buttons: options.buttons });
        return new Promise((resolve) => {
          g.__answer = (response) => {
            g.__answer = null;
            resolve({ response, checkboxChecked: false });
          };
        });
      }) as unknown as typeof dialog.showMessageBox;
    });
  });

  afterEach(async () => {
    // A test that failed can leave a question up: Cancel it, so the app can end.
    if (shell) await answer(2).catch(() => undefined);
    if (shell) await shell.close({ allowForcedExit: true }).catch(() => undefined);
    if (pid !== null) await until(async () => !isAlive(pid!), (dead) => dead, `core pid ${pid} to exit`, 10_000);
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  /** Starts a job that takes 10 s (the most the plugin takes) for each image; 64 of them outlast the test. */
  async function startJob(count = 64): Promise<string> {
    const [a, b] = (await call(api.GET("/project"))).project.cuts;
    const job = await call(api.POST("/jobs", {
      body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count }, settings: { step_delay_sec: 10 }, useCache: false },
    }));
    return job.id;
  }

  const isUnfinished = async (id: string) =>
    ["queued", "running"].includes((await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }))).state);

  const closeWindow = () => shell.app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });

  const answer = (response: number) =>
    shell.app.evaluate((_electron, chosen) => (globalThis as unknown as HeldBoxes).__answer?.(chosen), response);

  /** The `count`th message box, once it is up and waits for its answer. */
  async function box(count: number): Promise<Box> {
    const shown = await until(
      () => shell.app.evaluate(() => {
        const g = globalThis as unknown as HeldBoxes;
        return { boxes: g.__boxes, waits: g.__answer !== null };
      }),
      ({ boxes, waits }) => boxes.length >= count && waits,
      `message box ${count}`,
    );
    assert.equal(shown.boxes.length, count, JSON.stringify(shown.boxes));
    return shown.boxes[count - 1]!;
  }

  /** Runs `act` and waits until the app has ended: the last window closing quits it. */
  async function exitAfter(act: () => Promise<unknown>): Promise<void> {
    const exited = new Promise<void>((resolve) => shell.app.process().once("exit", () => resolve()));
    await act();
    let timer: NodeJS.Timeout | undefined;
    await Promise.race([
      exited,
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("the app did not end")), 20_000); }),
    ]).finally(() => clearTimeout(timer));
  }

  test("the question names the jobs, a new one is asked about, and Save as cancels them, saves and closes", async () => {
    const { app, page } = shell;
    const first = await startJob();

    // No folder chosen: the job goes on and the window stays.
    await stubSaveDialog(app, null);
    await closeWindow();
    const asked = await box(1);
    assert.deepEqual(asked.buttons, ["Save as…", "Don't save", "Cancel"]);
    assert.match(asked.detail ?? "", /1 job is still queued or running\. Save as… and Don't save both cancel it\./);
    await answer(0);
    // `answering` ends a moment after the folder dialog: the next close is tried until it asks.
    const target = path.join(work, "saved");
    await until(async () => {
      await closeWindow();
      return app.evaluate(() => (globalThis as unknown as HeldBoxes).__boxes.length);
    }, (count) => count >= 2, "the second question");
    assert.equal(await isUnfinished(first), true, "a cancelled folder dialog cancels no job");
    await box(2);

    // A job starts while the question is up: Save as cancels nothing yet and asks with the new number.
    const second = await startJob();
    await stubSaveDialog(app, target);
    await answer(0);
    const again = await box(3);
    assert.match(again.message, /2 jobs are still queued or running/);
    assert.deepEqual(again.buttons, ["Cancel jobs and save", "Go back"]);
    assert.equal(await isUnfinished(first), true);
    assert.equal(await isUnfinished(second), true);
    assert.equal(existsSync(target), false, "nothing was saved");
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();

    await exitAfter(() => answer(0));
    assert.equal(existsSync(path.join(target, "project.json")), true, "the project was saved where the user chose");
    for (const id of [first, second]) {
      const record = JSON.parse(await readFile(path.join(target, "runs", `${id}.json`), "utf8")) as { state: string };
      assert.equal(record.state, "cancelled");
    }
  });

  test("a job that ends meanwhile without saving its results keeps the window open after Save as", async () => {
    const { app, page } = shell;
    await writeFile(marker, "full", "utf-8");
    const id = await startJob(2); // ends after 20 s: time enough for the question on a busy machine
    await closeWindow();
    assert.match((await box(1)).detail ?? "", /1 job is still queued or running/);
    const read = async () => call(api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }));
    await until(async () => (await read()).saveError, Boolean, "the job to end without saving its results", 60_000);

    const target = path.join(work, "saved");
    await stubSaveDialog(app, target);
    await answer(0);
    const warned = await box(2);
    assert.equal(warned.type, "warning");
    assert.match(warned.detail ?? "", /1 job result is not saved\./);
    await answer(0);
    assert.equal(existsSync(path.join(target, "project.json")), true, "the project itself was saved");
    await page.getByTestId("project-name").filter({ hasText: /^saved$/ }).waitFor();
    // The page stops for it, like for a result that was not saved before.
    await page.locator("[data-testid=save-notice][data-kind=failed]")
      .filter({ hasText: /^The project was saved to its new folder\. 1 job result is not saved\..*Close again/ }).waitFor();
    assert.ok((await read()).saveError, "the core still has the results to save again");

    // The user gives them up: asked again once the notice could be read, the app ends.
    await page.waitForTimeout(1_100); // `AGAIN_AFTER_MS` in ui/src/frame/leaving.ts
    await exitAfter(closeWindow);
  });
});
