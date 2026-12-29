// No native dialog of an app under test reaches the screen: what no test answers is cancelled and
// reported, what a test answers works as before, and Windows itself sees no window of the app on a monitor.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { followingClient } from "../../test/current-opening.ts";
import { PAGE_DIALOG_WAIT_ENV, bundleForElectron } from "../../test/native-dialogs.ts";
import { clickMenu, stubOpenDialog, until, writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";
import { type WindowWatch, watchWindows } from "./screen-windows.ts";

describe("native dialogs in tests", () => {
  let shell: Launched;
  let work: string;
  let windows: WindowWatch | undefined;
  let atStart: string[] = [];
  /** The dialogs cancelled since the last call. */
  let read = 0;
  const cancelled = async (count: number) => {
    await until(async () => shell.cancelledDialogs.length, (n) => n >= read + count, `${count} reported dialogs`);
    const news = shell.cancelledDialogs.slice(read);
    read = shell.cancelledDialogs.length;
    return news;
  };

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-native-dialogs-")));
    const preload = await bundleForElectron(path.join(import.meta.dirname, "fixtures", "startup-dialog.ts"));
    shell = await launch({ [PAGE_DIALOG_WAIT_ENV]: "500" }, { preload });
    atStart = shell.cancelledDialogs.map((d) => d.title);
    read = atStart.length;
    if (process.platform === "win32") windows = await watchWindows(await shell.app.evaluate(() => process.pid));
    await shell.page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  });

  after(async () => {
    await windows?.stop();
    if (shell) await shell.close();
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("a dialog from before the app's first line is reported by the time launch() returns", () => {
    assert.deepEqual(atStart, ["While starting"]);
  });

  test("a dialog no test answers is cancelled and reported", async () => {
    const answers = await shell.app.evaluate(async ({ dialog, BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows()[0]!;
      dialog.showErrorBox("Broken", "the details");
      return {
        cancelId: (await dialog.showMessageBox(win, { message: "Save?", detail: "It changed.", buttons: ["Save", "Don't save", "Not now"], cancelId: 2 })).response,
        cancelLabel: (await dialog.showMessageBox({ message: "Sure?", buttons: ["Yes", "Cancel"] })).response,
        sync: dialog.showMessageBoxSync(win, { message: "Stop?", buttons: ["Yes", "No"] }),
        open: await dialog.showOpenDialog(win, { title: "Pick" }),
        openSync: dialog.showOpenDialogSync({ title: "Pick now" }) ?? null,
        save: await dialog.showSaveDialog(win, { title: "Keep" }),
        saveSync: dialog.showSaveDialogSync({ title: "Keep now" }),
      };
    });
    assert.deepEqual(answers, {
      cancelId: 2, cancelLabel: 1, sync: 1, open: { canceled: true, filePaths: [] }, openSync: null, save: { canceled: true, filePath: "" }, saveSync: "",
    });
    const reports = await cancelled(8);
    assert.deepEqual(reports.map((r) => [r.kind, r.title || r.message, r.answer]), [
      ["showErrorBox", "Broken", "closed"],
      ["showMessageBox", "Save?", "Not now"],
      ["showMessageBox", "Sure?", "Cancel"],
      ["showMessageBoxSync", "Stop?", "No"],
      ["showOpenDialog", "Pick", "cancelled"],
      ["showOpenDialogSync", "Pick now", "cancelled"],
      ["showSaveDialog", "Keep", "cancelled"],
      ["showSaveDialogSync", "Keep now", "cancelled"],
    ]);
    assert.equal(reports[1]!.detail, "It changed.");
  });

  test("the test's own answers win, also for a page's confirm", async () => {
    const { app, page } = shell;
    await stubOpenDialog(app, ["picked"]);
    assert.deepEqual(await app.evaluate(({ dialog }) => dialog.showOpenDialog({})), { canceled: false, filePaths: ["picked"] });
    page.once("dialog", (d) => void d.accept());
    assert.equal(await page.evaluate(() => window.confirm("Remove?")), true);
    assert.equal(await page.evaluate(() => window.confirm("Remove?")), false, "Playwright dismisses it without a listener");
    await new Promise((resolve) => setTimeout(resolve, 700)); // past the wait: an answered dialog is not reported
    assert.deepEqual(await cancelled(0), []);
    // A listener that answers nothing (tests that leave beforeunload to the shell have one).
    page.once("dialog", () => undefined);
    assert.equal(await page.evaluate(() => window.confirm("Forgotten?")), false);
    assert.deepEqual((await cancelled(1)).map((r) => [r.kind, r.message, r.answer]), [["page dialog", "Forgotten?", "Cancel"]]);
  });

  test("closing a window with unsaved work asks nobody on screen, and no window of the app was ever on one", async (t) => {
    const { app, page } = shell;
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint?: { baseUrl: string; token: string } } }> } };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    // A project first shown with two cuts opens in Fill, which has no cut count: show it, then import.
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
    await clickMenu(app, "workspace.arrange");
    await writeImages(path.join(work, "images"), 2, "cut");
    await call(followingClient(endpoint!).api.POST("/cuts/import", { body: { folder: path.join(work, "images") } }));
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    // No listener here: `launch` leaves the page's beforeunload to the shell. Before, Playwright's answer failed the test.
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]!.close());
    const [question] = await cancelled(1);
    assert.match(question!.message, /Save changes to "Untitled"/);
    assert.equal(question!.answer, "Cancel");
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "Cancel keeps the window open");

    // The teardown quits: now the test answers the question itself.
    await app.evaluate(({ dialog }) => {
      dialog.showMessageBox = (async () => ({ response: 1, checkboxChecked: false })) as typeof dialog.showMessageBox; // Don't save
    });
    if (!windows) return t.diagnostic("the screen is checked on Windows only");
    if (!windows.interactive) return t.diagnostic("no screen to check: this runs as a service, whose windows nobody sees");
    const seen = await windows.stop();
    windows = undefined;
    assert.ok(seen.some((w) => w.title.includes("KomaDirector")), `the watcher sees the app's own window off screen: ${JSON.stringify(seen)}`);
    assert.deepEqual(seen.filter((w) => w.onScreen || w.foreground), []);
  });
});
