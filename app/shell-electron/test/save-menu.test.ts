// Real Electron end-to-end tests for Save and Save as in the File menu, the top bar and the shortcuts
//: the menu follows the open project through New, Open, Close, Save as, a page reload and a core
// restart, and a command that cannot run says why instead of doing nothing. Save on a saved project says
// "Saved." only once what was typed is in project.json, and shows the error when the disk refuses it.
// The window stays off screen and never takes focus (KOMADIRECTOR_TEST=1, test/launch.ts).
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import { clickMenu, disabledMenu as allDisabled, stubOpenDialog, until, writeImages } from "./app-driver.ts";
import { type Launched, corePid, launch } from "./launch.ts";

/** Core hook, loaded by Python at startup: writing project.json fails like a full disk while the marker exists. */
const SITECUSTOMIZE = `
import errno
import os
from pathlib import Path

_marker = os.environ.get("KOMADIRECTOR_TEST_DISK_FULL_MARKER")

if _marker:
    from komadirector.project import store as _store

    _real_replace = _store.replace_file

    def _replace_file(src, dst):
        if Path(dst).name == "project.json" and Path(_marker).exists():
            raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        return _real_replace(src, dst)

    _store.replace_file = _replace_file
`.trimStart();

/** The disabled items of the File menu; Undo and Redo have their own test (edit-menu.test.ts). */
const disabledMenu = async (app: Launched["app"]) => (await allDisabled(app)).filter((id) => !id.startsWith("edit."));

const BOTH = ["project.save", "project.saveAs"];

describe("Save and Save as follow the open project", () => {
  let shell: Launched;
  let work: string;
  let saved: string;
  let diskFull: string;

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-save-menu-")));
    saved = path.join(work, "ep01");
    diskFull = path.join(work, "disk-full.marker");
    const hooks = path.join(work, "pyhook");
    await mkdir(hooks, { recursive: true });
    await writeFile(path.join(hooks, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    shell = await launch({
      PYTHONPATH: [hooks, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
      KOMADIRECTOR_TEST_DISK_FULL_MARKER: diskFull,
    });
    await ready();
  });
  after(async () => {
    try {
      await shell?.close();
    } finally {
      if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    }
  });

  const ready = async () => {
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await shell.page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  };
  const core = async () => {
    const endpoint = await shell.page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint);
    return followingClient(endpoint);
  };
  const project = async () => call((await core()).api.GET("/project"));
  const shows = (name: RegExp) => shell.page.getByTestId("project-name").filter({ hasText: name }).waitFor({ timeout: 15_000 });
  /** Waits until the menu disables exactly `items`, and checks that the top bar's buttons agree. */
  const menuIs = async (items: string[], when: string) => {
    await until(() => disabledMenu(shell.app), (now) => now.join() === items.join(), `disabled items ${when}: ${items.join() || "none"}`);
    assert.equal(await shell.page.getByTestId("save").isDisabled(), items.includes("project.save"), `Save button ${when}`);
    assert.equal(await shell.page.getByTestId("save-as").isDisabled(), items.includes("project.saveAs"), `Save as button ${when}`);
  };
  /** Answers the save dialog with `target` (null: cancelled) and counts how often it was asked. */
  const stubCountedSave = (target: string | null) =>
    shell.app.evaluate(({ dialog }, p) => {
      const g = globalThis as { __saveDialogs?: number };
      g.__saveDialogs = 0;
      dialog.showSaveDialog = (async () => {
        g.__saveDialogs = (g.__saveDialogs ?? 0) + 1;
        return { canceled: p === null, filePath: p ?? "" };
      }) as typeof dialog.showSaveDialog;
    }, target);
  const saveDialogs = () => shell.app.evaluate(() => (globalThis as { __saveDialogs?: number }).__saveDialogs ?? 0);

  test("the File menu lists Save before Save Project As…, with their shortcuts", async () => {
    const items = await shell.app.evaluate(({ Menu }, ids) =>
      ids.map((id) => {
        const item = Menu.getApplicationMenu()?.getMenuItemById(id);
        return item ? { label: item.label, accelerator: String(item.accelerator) } : null;
      }), BOTH);
    assert.deepEqual(items, [
      { label: "Save", accelerator: "CmdOrCtrl+S" },
      { label: "Save Project As…", accelerator: "CmdOrCtrl+Shift+S" },
    ]);
  });

  test("Untitled: Save asks for a folder; cancelling changes nothing", async () => {
    await shows(/^Untitled$/);
    await menuIs([], "for an untitled project");
    const before = await project();
    await stubCountedSave(null);
    await clickMenu(shell.app, "project.save");
    await until(saveDialogs, (n) => n === 1, "the save dialog");
    await menuIs([], "after cancelling");
    const now = await project();
    assert.deepEqual(
      { folder: now.folder, opening: now.opening, revision: now.revision, untitled: now.untitled },
      { folder: before.folder, opening: before.opening, revision: before.revision, untitled: true },
    );
  });

  test("Untitled: Ctrl+S saves it to the chosen folder; then only Save as is off", async () => {
    await stubCountedSave(saved);
    await shell.page.keyboard.press("Control+S");
    await shows(/^ep01$/);
    assert.equal(await saveDialogs(), 1, "one key press asks once");
    assert.equal(existsSync(path.join(saved, "project.json")), true);
    await menuIs(["project.saveAs"], "for a saved project");
  });

  test("saved project: Save as does nothing silently; the shortcut and a late menu click say why", async () => {
    const { page, app } = shell;
    const before = await project();
    await stubCountedSave(path.join(work, "never"));
    const notice = page.getByTestId("save-notice");
    for (const ask of [() => page.keyboard.press("Control+Shift+S"), () => clickMenu(app, "project.saveAs")]) {
      await ask();
      await notice.filter({ hasText: "only for an Untitled project" }).waitFor({ timeout: 5_000 });
      await page.getByTestId("dismiss-save-notice").click();
      await notice.waitFor({ state: "detached" });
    }
    assert.equal(await saveDialogs(), 0, "no folder is asked for");
    assert.equal((await project()).folder, before.folder);
  });

  test("Close turns both off and Ctrl+S says no project is open; New and Open turn them on again", async () => {
    const { page, app } = shell;
    await projectSwitch(page, "close", () => clickMenu(app, "project.close"));
    await page.getByTestId("no-project").waitFor();
    await menuIs(BOTH, "with no project");
    await page.keyboard.press("Control+S");
    await page.getByTestId("save-notice").filter({ hasText: "No project is open." }).waitFor({ timeout: 5_000 });

    await clickMenu(app, "project.new");
    await shows(/^Untitled$/);
    await menuIs([], "after New");
    assert.equal(await page.getByTestId("save-notice").count(), 0, "the notice goes with the state it was about");

    await stubOpenDialog(app, [saved]);
    await clickMenu(app, "project.open");
    await shows(/^ep01$/);
    await menuIs(["project.saveAs"], "after Open");
  });

  test("both are off while an Open is still under way", async () => {
    const { page, app } = shell;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/project/open", async (route) => {
      await gate;
      await route.continue();
    });
    try {
      await stubOpenDialog(app, [saved]);
      await clickMenu(app, "project.open");
      await menuIs(BOTH, "during Open");
    } finally {
      await unrouteAndWait(page, release);
    }
    await menuIs(["project.saveAs"], "after that Open");
  });

  test("a page reload and a core restart end with the right menu", async () => {
    const { page, app } = shell;
    await page.reload();
    await ready();
    await shows(/^ep01$/);
    await menuIs(["project.saveAs"], "after a reload");

    const pid = await corePid(app);
    assert.ok(pid);
    process.kill(pid);
    await until(() => disabledMenu(app), (now) => now.join() === BOTH.join(), "both off while the core is gone");
    await until(() => corePid(app), (now) => now !== null && now !== pid, "a new core", 30_000);
    await ready();
    await shows(/^ep01$/);
    await menuIs(["project.saveAs"], "after a core restart");
  });

  test("saved project: File > Save writes the prompt being typed, then says Saved.", async () => {
    const { page, app } = shell;
    await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "panel"));
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
    await page.getByTestId("workspace-fill").click();
    await page.getByTestId("fill-advanced-toggle").click();
    // Fill classifies the gap with a job of its own; its result must not meet the full disk below.
    const client = await core();
    await until(async () => (await call(client.api.GET("/project"))).project.gaps[0]?.gapClass ?? null, (c) => c !== null, "the gap's class");
    await until(async () => (await call(client.api.GET("/jobs"))).jobs, (jobs) => jobs.every((j) => j.state === "succeeded"), "the job to end");

    await stubCountedSave(path.join(work, "never"));
    await page.getByTestId("gap-prompt").fill("she looks up");
    await clickMenu(app, "project.save");
    await page.getByTestId("save-notice").filter({ hasText: /^Saved\./ }).waitFor({ timeout: 10_000 });
    assert.match(await readFile(path.join(saved, "project.json"), "utf-8"), /she looks up/);
    assert.equal(await saveDialogs(), 0, "a saved project asks for no folder");
    assert.equal((await project()).folder, saved);
    await page.getByTestId("save-notice").waitFor({ state: "detached", timeout: 10_000 });
  });

  test("saved project: a full disk shows the error and not Saved.; Save works again once there is room", async () => {
    const { page } = shell;
    const prompt = page.getByTestId("gap-prompt");
    await writeFile(diskFull, "full", "utf-8");
    await prompt.fill("and smiles");
    await prompt.press("Control+S");
    const notice = page.getByTestId("save-notice");
    await notice.filter({ hasText: /^Not saved: .*No space left on device/ }).waitFor({ timeout: 10_000 });
    assert.doesNotMatch(await readFile(path.join(saved, "project.json"), "utf-8"), /and smiles/);
    assert.equal(await prompt.inputValue(), "and smiles", "the text is still there");

    await rm(diskFull);
    await prompt.press("Control+S");
    await notice.filter({ hasText: /^Saved\./ }).waitFor({ timeout: 10_000 });
    assert.match(await readFile(path.join(saved, "project.json"), "utf-8"), /and smiles/);
  });

  test("Untitled: a prompt being typed is on screen, in the copy and in the original", async () => {
    const { page, app } = shell;
    const ways = {
      "Ctrl+S": () => page.keyboard.press("Control+S"),
      "File > Save": () => clickMenu(app, "project.save"),
      "File > Save Project As": () => clickMenu(app, "project.saveAs"),
    };
    let n = 0;
    for (const [way, save] of Object.entries(ways)) {
      n += 1;
      const text = `typed, then ${way}`;
      const target = path.join(work, `typed-${n}`);
      await projectSwitch(page, "untitled", () => clickMenu(app, "project.new"));
      await shows(/^Untitled$/);
      const original = (await project()).folder;
      await stubOpenDialog(app, await writeImages(path.join(work, "images"), 2, "panel"));
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("import-files").first().click();
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-advanced-toggle").click();
      const client = await core();
      await until(async () => (await call(client.api.GET("/project"))).project.gaps[0]?.gapClass ?? null, (c) => c !== null, "the gap's class");
      await until(async () => (await call(client.api.GET("/jobs"))).jobs, (jobs) => jobs.every((j) => j.state === "succeeded"), "the job to end");
      await stubCountedSave(target);
      await page.getByTestId("gap-prompt").fill(text);
      await save();
      await shows(new RegExp(`^typed-${n}$`));
      assert.equal(await page.getByTestId("gap-prompt").inputValue(), text, way);
      for (const folder of [target, original]) {
        assert.ok((await readFile(path.join(folder, "project.json"), "utf-8")).includes(text), `${way}: ${folder}`);
      }
    }
  });
});
