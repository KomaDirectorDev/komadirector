// Text being typed, or something not applied, when the app is closed or quit: real Electron main + preload + compiled UI + real Python
// core. The gap prompt and the timeline length are saved before the window closes and before the question about an
// untitled project; a failed save keeps the window open and says why; asking again closes it, whatever the core or
// the page does. The window stays off screen and never takes focus (KOMADIRECTOR_TEST=1, test/launch.ts); the native
// message boxes and dialogs are stubbed.
import assert from "node:assert/strict";
import { mkdtemp, readFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import { followingClient } from "../../test/current-opening.ts";
import { clickMenu, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { waitForQuit } from "./app-quit.ts";
import { type Launched, launch } from "./launch.ts";

interface Boxes { __boxes: string[]; __details: string[]; __answers: number[] }
const PROMPTS = "**/gaps/*/*/prompt";
/** Asking again counts only this long after the reason came up (`AGAIN_AFTER_MS` in ui/src/frame/leaving.ts). */
const AGAIN_AFTER_MS = 1_000;

// Two apps at a time: most of each test is waiting for a launch.
describe("closing the app while typing", { concurrency: 2 }, () => {
  let work: string;
  let images: string;
  let count = 0;
  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-close-typed-")));
    images = path.join(work, "images");
    await writeImages(images, 2, "cut");
  });
  after(async () => {
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  /** Runs `body` with an app that shows a project with two cuts (saved, or untitled) in Fill. */
  async function withApp(untitled: boolean, body: (t: Awaited<ReturnType<typeof open>>) => Promise<void>): Promise<void> {
    const shell = await launch();
    try {
      await body(await open(shell, untitled));
    } finally {
      await shell.close().catch(() => undefined); // most tests have closed it already
    }
  }

  async function open(shell: Launched, untitled: boolean) {
    const { app, page } = shell;
    page.on("dialog", () => undefined); // beforeunload is answered by the shell, not by Playwright
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> } };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint);
    const core = followingClient(endpoint);
    count += 1;
    const n = count;
    if (!untitled) {
      await call(core.api.POST("/project/create", { body: { folder: path.join(work, `saved-${n}`) } }));
      await page.getByTestId("project-name").filter({ hasText: `saved-${n}` }).waitFor();
    }
    await call(core.api.POST("/cuts/import", { body: { folder: images } }));
    const { folder } = await call(core.api.GET("/project"));
    await clickMenu(app, "workspace.fill");
    await page.getByTestId("fill-advanced-toggle").click();
    const prompt = page.getByTestId("gap-prompt");
    await prompt.waitFor();
    // Fill classifies the gap with a job of its own: its result must not meet the end of the app.
    await until(async () => (await call(core.api.GET("/project"))).project.gaps[0]?.gapClass ?? null, (c) => c !== null, "the gap's class");
    await until(async () => (await call(core.api.GET("/jobs"))).jobs, (jobs) => jobs.every((j) => j.state === "succeeded"), "the job to end");
    // Records every message box and answers them in order (then with the first button).
    const answerBoxes = (answers: number[]) => app.evaluate(({ dialog }, queued) => {
      const g = globalThis as unknown as Boxes;
      g.__boxes = [];
      g.__details = [];
      g.__answers = queued;
      dialog.showMessageBox = (async (...args: unknown[]) => {
        const box = args.at(-1) as { message: string; detail?: string };
        g.__boxes.push(box.message);
        g.__details.push(box.detail ?? "");
        return { response: g.__answers.shift() ?? 0, checkboxChecked: false };
      }) as typeof dialog.showMessageBox;
    }, answers);
    await answerBoxes([]);
    const child = app.process();
    const exited = new Promise<void>((resolve) => child.once("exit", () => resolve()));
    // How long the shell's log was at the last request: only a quit that begins after it answers that request, so a
    // second close that the app ignores is told from a process that is slow to go (app-quit.ts).
    let asked = 0;
    const ask = async (request: () => Promise<void>): Promise<void> => {
      asked = (await shell.shellLog()).length;
      await request();
    };
    return {
      app, page, prompt, folder, answerBoxes,
      target: path.join(work, `copy-${n}`),
      boxes: () => app.evaluate(() => (globalThis as unknown as Boxes).__boxes),
      details: () => app.evaluate(() => (globalThis as unknown as Boxes).__details),
      intent: page.getByTestId("intent-card").locator("textarea").first(),
      typeIntent: async (text: string) => {
        await page.getByTestId("fill-advanced-toggle").click(); // the intent is hidden while Advanced is open
        await page.getByTestId("intent-card").locator("textarea").first().fill(text);
      },
      close: () => ask(() => app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); })),
      quit: () => ask(() => app.evaluate(({ app: a }) => { a.quit(); })),
      running: () => child.exitCode === null,
      /** The last request made the app quit within `ms`, and its process went away after that. */
      ended: (ms = 20_000) => waitForQuit({ shellLog: shell.shellLog, state: shell.state, exited }, asked, { quit: ms }),
      refuse: () => page.route(PROMPTS, (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": "*" },
        body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
      })),
      says: (text: RegExp) => page.locator("[data-testid=save-notice][data-kind=failed]").filter({ hasText: text }).waitFor({ timeout: 10_000 }),
    };
  }
  const onDisk = async (folder: string) => {
    const { gaps, timeline } = JSON.parse(await readFile(path.join(folder, "project.json"), "utf-8")) as {
      gaps: { prompt: { text: string; negative: string } }[]; timeline: { durationFrames: number }[];
    };
    return { prompt: gaps[0]?.prompt.text ?? "", negative: gaps[0]?.prompt.negative ?? "", length: timeline[0]?.durationFrames };
  };

  test("saved project: closing the window saves the prompt being typed", () => withApp(false, async (t) => {
    await t.prompt.fill("typed, then closed");
    await t.close();
    await t.ended();
    assert.equal((await onDisk(t.folder)).prompt, "typed, then closed");
  }));

  test("saved project: a negative prompt being typed is saved on quit and shown after the app starts again", () => withApp(false, async (t) => {
    await t.prompt.fill("she turns around");
    await t.page.getByTestId("gap-negative-prompt").fill("blurry, extra fingers");
    await t.quit();
    await t.ended();
    const { prompt, negative } = await onDisk(t.folder);
    assert.deepEqual({ prompt, negative }, { prompt: "she turns around", negative: "blurry, extra fingers" });

    const again = await launch();
    try {
      const { app, page } = again;
      await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
      // The core is ready before the page shows its project; an Open chosen in between is not run.
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await stubOpenDialog(app, [t.folder]);
      await clickMenu(app, "project.open");
      await page.getByTestId("project-name").filter({ hasText: path.basename(t.folder) }).waitFor({ timeout: 30_000 });
      await clickMenu(app, "workspace.fill");
      await page.getByTestId("fill-advanced-toggle").click();
      assert.equal(await page.getByTestId("gap-negative-prompt").inputValue(), "blurry, extra fingers");
      assert.equal(await page.getByTestId("gap-prompt").inputValue(), "she turns around");
    } finally {
      await again.close().catch(() => undefined);
    }
  }));

  test("saved project: quitting saves the length being typed", () => withApp(false, async (t) => {
    await clickMenu(t.app, "workspace.timeline");
    await t.page.locator(".timeline-clip button").first().click();
    await t.page.getByLabel("Duration in frames").fill("37");
    await t.quit();
    await t.ended();
    assert.equal((await onDisk(t.folder)).length, 37);
  }));

  test("Untitled: Save as in the close question has the prompt being typed in the copy", () => withApp(true, async (t) => {
    await stubSaveDialog(t.app, t.target);
    await t.prompt.fill("typed, then Save as");
    await t.quit();
    await t.ended();
    assert.equal((await onDisk(t.target)).prompt, "typed, then Save as");
  }));

  test("Untitled: Don't save asks once, also after the typed text was saved", () => withApp(true, async (t) => {
    // The third answer would be Cancel: a second question would leave the app open.
    await t.answerBoxes([1, 2]);
    await t.prompt.fill("not wanted");
    await t.close();
    await t.ended();
  }));

  test("a refused save keeps the window open and says why; closing again closes it", () => withApp(false, async (t) => {
    await t.refuse();
    await t.prompt.fill("no room for this");
    await t.close();
    await t.says(/^Not saved: No space left on device/);
    assert.equal(t.running(), true);
    assert.equal(await t.prompt.inputValue(), "no room for this");
    assert.deepEqual(await t.boxes(), []);
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.close();
    await t.ended();
  }));

  test("Untitled: a refused save comes before the question; quitting again asks it", () => withApp(true, async (t) => {
    await t.refuse();
    await t.answerBoxes([1]); // Don't save
    await t.prompt.fill("no room for this");
    await t.quit();
    await t.says(/^Not saved: No space left on device/);
    assert.deepEqual(await t.boxes(), [], "not asked yet");
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  test("a core that never answers does not keep the app open: quitting again quits", () => withApp(false, async (t) => {
    await t.page.route(PROMPTS, () => undefined); // never answered
    await t.prompt.fill("never answered");
    await t.quit();
    await t.says(/^Not saved: The core did not answer in time\./);
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  test("a page that hangs does not keep the app open: the shell asks, and closes", () => withApp(false, async (t) => {
    await t.answerBoxes([1]); // Close anyway
    await t.prompt.fill("the page hangs");
    await t.page.evaluate(() => window.addEventListener("beforeunload", () => { setTimeout(() => { for (;;); }, 0); }));
    await t.close();
    await t.ended(30_000);
  }));

  for (const way of ["close", "quit"] as const) {
    test(`saved project: ${way} stops once for an intent that is not applied; again it ends the app`, () => withApp(false, async (t) => {
      await t.typeIntent("she turns around");
      await t[way]();
      await t.says(/^Not applied yet, so not saved: the intent \(Save intent\)\. Do it again/);
      assert.equal(t.running(), true);
      assert.equal(await t.intent.inputValue(), "she turns around");
      assert.deepEqual(await t.boxes(), []);
      await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
      await t[way]();
      await t.ended();
      assert.ok(!(await readFile(path.join(t.folder, "project.json"), "utf-8")).includes("she turns around"), "not applied for the user");
    }));
  }

  test("Untitled: the question names the intent; Save as saves and stays open, and quitting again quits", () => withApp(true, async (t) => {
    await stubSaveDialog(t.app, t.target);
    await t.prompt.fill("in the copy");
    await t.typeIntent("she turns around");
    await t.quit();
    await t.says(/^The project was saved to its new folder\. Not applied yet, so not saved: the intent \(Save intent\)\./);
    assert.equal(t.running(), true);
    assert.equal((await t.boxes()).length, 1, "asked once");
    assert.match((await t.details())[0]!, /Not applied yet, so not saved: the intent \(Save intent\)\./);
    assert.equal(await t.intent.inputValue(), "she turns around");
    assert.equal((await onDisk(t.target)).prompt, "in the copy");
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  test("Untitled: Don't save gives the intent up without another stop", () => withApp(true, async (t) => {
    await t.answerBoxes([1, 2]); // a second question would be cancelled and leave the app open
    await t.typeIntent("she turns around");
    await t.close();
    await t.ended();
  }));

  test("nothing typed: the window closes at once, asking nothing", () => withApp(false, async (t) => {
    const began = Date.now();
    await t.close();
    await t.ended();
    console.log(`closed in ${Date.now() - began} ms`);
  }));
});
