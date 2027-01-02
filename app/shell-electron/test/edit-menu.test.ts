// Real Electron test of the Edit menu: Undo and Redo act on the text of a field that has the focus, and else on the
// cuts of the Grid (#121). The window stays off screen and never takes focus (test/launch.ts).
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { clickMenu, disabledMenu, stubOpenDialog, until, writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

describe("the Edit menu's Undo and Redo", () => {
  let shell: Launched;
  let work: string;
  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-edit-menu-")));
    shell = await launch();
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await shell.page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  });
  after(async () => {
    try {
      // The project has unsaved cuts: Don't save, when the app asks as it closes.
      await shell?.app.evaluate(({ dialog }) => {
        dialog.showMessageBox = (async () => ({ response: 1, checkboxChecked: false })) as typeof dialog.showMessageBox;
      });
      await shell?.close();
    } finally {
      if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    }
  });

  for (const kind of ["textarea", "input"] as const) {
    test(`text typed in a field (${kind}) is undone and redone by the menu and by the keys`, async () => {
      const { page, app } = shell;
      await page.evaluate((tag) => {
        document.getElementById("typed")?.remove();
        const field = document.createElement(tag);
        field.id = "typed";
        document.body.append(field);
        field.focus();
      }, kind);
      // One input, so one undo step: the browser makes several of letters typed with pauses between them.
      await page.keyboard.insertText("hello");
      const field = page.locator("#typed");
      const is = (text: string, what: string) => until(() => field.inputValue(), (v) => v === text, what);
      await is("hello", "typed");
      await clickMenu(app, "edit.undo");
      await is("", "menu Undo");
      await clickMenu(app, "edit.redo");
      await is("hello", "menu Redo");
      await page.keyboard.press("Control+Z");
      await is("", "Ctrl+Z");
      await page.keyboard.press("Control+Y");
      await is("hello", "Ctrl+Y");
      await page.keyboard.press("Control+Z");
      await page.keyboard.press("Control+Shift+Z");
      await is("hello", "Ctrl+Shift+Z");
      assert.equal(await page.evaluate(() => document.activeElement?.id), "typed");
    });
  }

  test("the menu lists the usual entries, with the keys of Undo and Redo", async () => {
    const entries = await shell.app.evaluate(({ Menu }) => {
      const edit = Menu.getApplicationMenu()?.items.find((item) => item.label === "Edit");
      return edit?.submenu?.items.filter((item) => item.type !== "separator").map((item) => `${item.label}${item.id ? ` ${String(item.accelerator)}` : ""}`);
    });
    const isMac = process.platform === "darwin";
    assert.deepEqual(entries?.slice(0, 5), ["Undo CmdOrCtrl+Z", `Redo ${isMac ? "Shift+Cmd+Z" : "Ctrl+Y"}`, "Cut", "Copy", "Paste"]);
    assert.deepEqual(entries?.slice(-2), ["Delete", "Select All"]);
  });

  test("with the Grid in use the menu undoes and redoes a removal and a move, and is off when nothing is left", async () => {
    const { page, app } = shell;
    await page.evaluate(() => document.getElementById("typed")?.remove());
    const off = (items: string[], when: string) =>
      until(async () => (await disabledMenu(app)).filter((id) => id.startsWith("edit.")), (now) => now.join() === items.join(), `Edit entries off ${when}`);
    const names = () => page.getByTestId("cut-cell").evaluateAll((cells) => cells
      .sort((a, b) => Number(a.getAttribute("data-index")) - Number(b.getAttribute("data-index"))).map((el) => el.getAttribute("data-cut-id")).join());
    const shows = (ids: string, what: string) => until(names, (now) => now === ids, what);

    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 3, "cut"));
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("import-files").click();
    await shows("c001,c002,c003", "the imported cuts");
    await off(["edit.undo", "edit.redo"], "after an import");
    await page.locator('[data-cut-id="c001"]').click();
    await page.keyboard.press("Alt+End");
    await shows("c002,c003,c001", "the move");
    await off(["edit.redo"], "after the move");
    await page.locator('[data-cut-id="c003"]').click();
    await page.keyboard.press("Delete");
    await shows("c002,c001", "the removal");
    await off(["edit.redo"], "after the removal");

    // A step asked for while another is on its way does nothing, so each waits until the menu offers it.
    await clickMenu(app, "edit.undo");
    await shows("c002,c003,c001", "Undo of the removal");
    await off([], "with a step on both sides");
    await page.keyboard.press("Control+Z");
    await shows("c001,c002,c003", "Ctrl+Z of the move");
    await off(["edit.undo"], "with every step undone");
    await page.keyboard.press("Control+Y");
    await shows("c002,c003,c001", "Ctrl+Y of the move");
    await off([], "with a step on both sides again");
    await clickMenu(app, "edit.redo");
    await shows("c002,c001", "both steps again");
    await off(["edit.redo"], "with every step done again");
  });
});
