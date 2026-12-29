// Closing the window or quitting with job results that could not be saved: real Electron main + preload + UI +
// Python core. A `sitecustomize.py` makes the core fail to write run records while a marker file exists, as on a full
// disk. The app used to go without a word, and the results could no longer be saved. Now it stops once and says how
// many there are and where to save them; asking again closes it, and so does a close after they were saved.
// The window stays off screen and never takes focus (KOMADIRECTOR_TEST=1, test/launch.ts).
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { followingClient } from "../../test/current-opening.ts";
import { until, writeImages } from "./app-driver.ts";
import { waitForQuit } from "./app-quit.ts";
import { launch } from "./launch.ts";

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

/** Asking again counts only this long after the reason came up (`AGAIN_AFTER_MS` in ui/src/frame/leaving.ts). */
const AGAIN_AFTER_MS = 1_000;

describe("ending the app with results that are not saved", { concurrency: 2 }, () => {
  let work: string;
  let images: string;
  let count = 0;
  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-quit-unsaved-")));
    images = path.join(work, "images");
    await writeImages(images, 2, "cut");
    await mkdir(path.join(work, "pyhook"));
    await writeFile(path.join(work, "pyhook", "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
  });
  after(async () => {
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  /** Runs `body` with an app that shows a saved project with two cuts, on a disk that is full. */
  async function withApp(body: (t: Awaited<ReturnType<typeof start>>["driver"]) => Promise<void>): Promise<void> {
    const { shell, driver } = await start();
    try {
      await body(driver);
    } finally {
      await shell.close().catch(() => undefined); // usually closed already
    }
  }

  async function start() {
    const n = (count += 1);
    const marker = path.join(work, `disk-full-${n}`);
    const hook = path.join(work, "pyhook");
    const existing = process.env.PYTHONPATH;
    const shell = await launch({
      PYTHONPATH: existing ? `${hook}${path.delimiter}${existing}` : hook,
      KOMADIRECTOR_TEST_DISK_FULL_MARKER: marker,
    });
    try {
      const { app, page } = shell;
      page.on("dialog", () => undefined); // beforeunload is answered by the shell, not by Playwright
      await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
      await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
      const endpoint = await page.evaluate(async () => {
        const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> } };
        return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
      });
      assert.ok(endpoint);
      const { api } = followingClient(endpoint);
      await call(api.POST("/project/create", { body: { folder: path.join(work, `saved-${n}`) } }));
      await page.getByTestId("project-name").filter({ hasText: `saved-${n}` }).waitFor();
      await call(api.POST("/cuts/import", { body: { folder: images } }));
      await app.evaluate(({ dialog }) => {
        const g = globalThis as unknown as { __boxes: string[] };
        g.__boxes = [];
        dialog.showMessageBox = (async (...args: unknown[]) => {
          g.__boxes.push((args.at(-1) as { message: string }).message);
          return { response: 0, checkboxChecked: false };
        }) as typeof dialog.showMessageBox;
      });
      await writeFile(marker, "full", "utf-8");
      const child = app.process();
      const exited = new Promise<void>((resolve) => child.once("exit", () => resolve()));
      let asked = 0;
      const ask = async (request: () => Promise<void>): Promise<void> => {
        asked = (await shell.shellLog()).length;
        await request();
      };
      const driver = {
        page, marker,
        /** Runs a job whose result cannot be saved; the page then counts `total` of them. */
        loseResult: async (total: number): Promise<string> => {
          const [a, b] = (await call(api.GET("/project"))).project.cuts;
          const { id } = await call(api.POST("/jobs", {
            body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 1 }, useCache: false },
          }));
          await until(async () => (await call(api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }))).saveError, Boolean, "the save to fail");
          await page.getByTestId("jobs-unsaved").filter({ hasText: `${total} not saved` }).waitFor();
          return id;
        },
        /** Starts a job that ends after 10 s, and waits until the page shows it. */
        startJob: async (): Promise<void> => {
          // The project opened without a gap, so in Arrange. Fill would classify the gap with a job of its own, whose
          // result could not be saved either and would count too.
          await page.locator("[data-testid=workspace-arrange][aria-pressed=true]").waitFor();
          assert.deepEqual((await call(api.GET("/jobs"))).jobs, [], "no job of the app's own");
          const [a, b] = (await call(api.GET("/project"))).project.cuts;
          await call(api.POST("/jobs", {
            body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 1 }, settings: { step_delay_sec: 10 }, useCache: false },
          }));
          await page.getByTestId("jobs-running").filter({ hasText: "1 running" }).waitFor();
        },
        close: () => ask(() => app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); })),
        quit: () => ask(() => app.evaluate(({ app: a }) => { a.quit(); })),
        running: () => child.exitCode === null,
        boxes: () => app.evaluate(() => (globalThis as unknown as { __boxes: string[] }).__boxes),
        notice: (text: RegExp) => page.locator("[data-testid=save-notice][data-kind=failed]").filter({ hasText: text }),
        ended: () => waitForQuit({ shellLog: shell.shellLog, state: shell.state, exited }, asked),
      };
      return { shell, driver };
    } catch (error) {
      await shell.close().catch(() => undefined);
      throw error;
    }
  }

  test("quitting stops once and says so, and again for a new one; then it quits", () => withApp(async (t) => {
    await t.loseResult(1);
    await t.quit();
    await t.notice(/^1 job result is not saved\. Open Jobs and choose Save results again\. Close again to leave without saving it\./).waitFor();
    assert.equal(t.running(), true);

    await t.loseResult(2);
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit(); // the second result was not named yet
    await t.notice(/^2 job results are not saved\. .* Close again to leave without saving them\./).waitFor();
    assert.equal(t.running(), true);
    assert.deepEqual(await t.boxes(), [], "no message box");

    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  test("a job that ends without saving its results while it is asked about stops the quit once", () => withApp(async (t) => {
    await t.startJob();
    await t.quit();
    const question = t.page.getByTestId("switch-with-jobs");
    await question.filter({ hasText: "1 job is still queued or running" }).waitFor();
    await question.filter({ hasText: "The jobs have ended" }).waitFor({ timeout: 30_000 });
    await question.getByRole("button", { name: "Continue" }).click();
    await t.notice(/^1 job result is not saved\. .* Close again to leave without saving it\./).waitFor();
    assert.equal(t.running(), true);

    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  test("closing the window stops once; after Save results again it closes at once", () => withApp(async (t) => {
    const id = await t.loseResult(1);
    await t.close();
    await t.notice(/^1 job result is not saved\./).waitFor();
    assert.equal(t.running(), true);

    await rm(t.marker); // space is freed
    await t.page.getByTestId("jobs-indicator").click();
    await t.page.locator(`[data-testid="job"][data-job-id="${id}"]`).getByTestId("job-save-again").click();
    await t.page.getByTestId("jobs-unsaved").waitFor({ state: "detached" });
    await t.page.getByTestId("save-notice").waitFor({ state: "detached" }); // its reason is gone
    await t.close();
    await t.ended();
  }));
});
