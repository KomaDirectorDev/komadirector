// End-to-end tests of the close-window prompt for an untitled project with content:
// real Electron main + preload + compiled UI + real Python core. The native message boxes and the
// save dialog are stubbed in the main process; everything else is real.
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { clickMenu, isAlive, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, type Launched, launch } from "./launch.ts";

interface Box {
  type?: string | undefined;
  message: string;
  detail?: string | undefined;
  buttons?: string[] | undefined;
}
interface PromptTestGlobal {
  __boxes: Box[];
  __answers: number[];
  __realFetch?: typeof fetch;
}

describe("close prompt for an untitled project", () => {
  let shell: Launched;
  let work: string;
  let pid: number | null = null;

  /** Answers the next message boxes in order and records each one shown. */
  async function answerBoxes(answers: number[]): Promise<void> {
    await shell.app.evaluate(({ dialog }, queued) => {
      const g = globalThis as unknown as PromptTestGlobal;
      g.__boxes = [];
      g.__answers = [...queued];
      dialog.showMessageBox = (async (...args: unknown[]) => {
        const options = (args.length > 1 ? args[1] : args[0]) as Box;
        g.__boxes.push({ type: options.type, message: options.message, detail: options.detail, buttons: options.buttons });
        return { response: g.__answers.shift() ?? 0, checkboxChecked: false };
      }) as typeof dialog.showMessageBox;
    }, answers);
  }

  function boxes(): Promise<Box[]> {
    return shell.app.evaluate(() => (globalThis as unknown as PromptTestGlobal).__boxes);
  }

  function closeWindow(): Promise<void> {
    return shell.app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });
  }

  function windowCount(): Promise<number> {
    return shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().filter((w) => !w.isDestroyed()).length);
  }

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-close-prompt-")));
    shell = await launch();
    const { app, page } = shell;
    // The page's beforeunload reaches Playwright as a dialog, but Electron answers it with the
    // shell's prompt (will-prevent-unload) and shows none: with a listener Playwright leaves it alone.
    page.on("dialog", () => undefined);
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
    pid = await corePid(app);
    // Give the untitled project content, so closing the window asks.
    await clickMenu(app, "workspace.arrange");
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "cut"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
  });

  after(async () => {
    if (shell) await shell.close().catch(() => undefined);
    if (pid !== null) await until(async () => !isAlive(pid!), (dead) => dead, `core pid ${pid} to exit`, 10_000);
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("Don't save keeps the window open and shows the error when the core cannot close the project", async () => {
    const { app, page } = shell;
    await app.evaluate(() => {
      const g = globalThis as unknown as PromptTestGlobal;
      g.__realFetch = globalThis.fetch;
      globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/project/close")) {
          return new Response(JSON.stringify({ error: { type: "ProjectError", message: "disk is read-only" } }), { status: 409 });
        }
        return g.__realFetch!(input, init);
      }) as typeof fetch;
    });
    try {
      await answerBoxes([1, 0]); // Don't save, then Keep open
      await closeWindow();
      const shown = await until(boxes, (b) => b.length >= 2, "the error after Don't save");
      assert.deepEqual(shown[0]?.buttons, ["Save as…", "Don't save", "Cancel"]);
      assert.equal(shown[1]?.type, "error");
      assert.match(shown[1]?.message ?? "", /could not be discarded/);
      await new Promise((r) => setTimeout(r, 500)); // a wrong close would have happened by now
      assert.equal(await windowCount(), 1, "the window stays open");
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    } finally {
      await app.evaluate(() => {
        const g = globalThis as unknown as PromptTestGlobal;
        if (g.__realFetch) globalThis.fetch = g.__realFetch;
      });
    }
  });

  test("Save as saves the project and then closes the window", async () => {
    const { app } = shell;
    const target = path.join(work, "saved");
    await answerBoxes([0]); // Save as…
    await stubSaveDialog(app, target);
    const exited = new Promise<void>((resolve) => app.process().once("exit", () => resolve()));
    await closeWindow();
    // The last window closing quits the app.
    await Promise.race([
      exited,
      new Promise((_, reject) => setTimeout(() => reject(new Error("the window did not close after Save as")), 20_000)),
    ]).catch(async (error: unknown) => {
      throw new Error(`${String(error)}; message boxes: ${JSON.stringify(await boxes())}`, { cause: error });
    });
    assert.equal(existsSync(path.join(target, "project.json")), true, "the project was saved where the user chose");
  });
});
