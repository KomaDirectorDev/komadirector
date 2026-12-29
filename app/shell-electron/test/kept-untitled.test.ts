// Untitled projects with unsaved work that are not open stay reachable: real Electron main, preload,
// compiled UI and Python core. The window stays off screen (KOMADIRECTOR_TEST=1, test/launch.ts).
import { call, type CoreClient } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { stubOpenDialog, writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

describe("kept Untitled projects", () => {
  let work: string;
  let shell: Launched | null = null;
  let client: CoreClient;

  /** Starts the app on the test's own app data, as the user's next start would. */
  async function start(): Promise<void> {
    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, "config") });
    const { page } = shell;
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint, "core endpoint must be ready");
    client = followingClient(endpoint);
    await named(/^Untitled$/);
  }

  async function quit(): Promise<void> {
    await shell!.close();
    shell = null;
  }

  const named = (name: RegExp) => shell!.page.getByTestId("project-name").filter({ hasText: name }).waitFor({ timeout: 15_000 });
  const folder = async () => (await call(client.api.GET("/project"))).folder;

  /** Gives the open project `count` cuts and waits until the page shows them. */
  async function importCuts(count: number, name: string): Promise<void> {
    await call(client.api.POST("/cuts/import", { body: { files: await writeImages(path.join(work, name), count, name) } }));
    await shell!.page.getByTestId("workspace-arrange").click();
    await shell!.page.getByTestId("cut-count").filter({ hasText: `${count} cuts` }).waitFor({ timeout: 15_000 });
  }

  /** Opens a project folder as the user does, and waits until the switch is over: the next step can also quit. */
  async function open(target: string): Promise<void> {
    await stubOpenDialog(shell!.app, [target]);
    const { page } = shell!;
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await named(new RegExp(`^${path.basename(target)}$`));
  }

  beforeEach(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-kept-untitled-")));
    await start();
    // A saved project for Recent, which launch would open if no unsaved work were left.
    await call(client.api.POST("/project/create", { body: { folder: path.join(work, "saved") } }));
    await named(/^saved$/);
    await call(client.api.POST("/project/untitled", { body: {} }));
    await named(/^Untitled$/);
  });

  afterEach(async () => {
    await shell?.close({ allowForcedExit: true }).catch(() => undefined);
    shell = null;
    await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("the reported steps: work left in Untitled opens again, ahead of a newer empty Untitled and Recent", async () => {
    const first = await folder();
    await importCuts(2, "first");
    await open(path.join(work, "saved"));
    const { page } = shell!;
    await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
    await named(/^Untitled$/);
    const empty = await folder();
    assert.notEqual(empty, first);
    await quit();

    await start();
    assert.equal(await folder(), first);
    assert.equal(existsSync(empty), false, "the empty one is tidied up");
    await open(path.join(work, "saved")); // so that quitting asks nothing
  });

  test("with two of them, launch opens the newest and offers the other, beside a project and without one", async () => {
    const first = await folder();
    await importCuts(2, "first");
    await call(client.api.POST("/project/untitled", { body: {} }));
    await named(/^Untitled$/);
    const second = await folder();
    assert.notEqual(second, first);
    await importCuts(3, "second");
    await open(path.join(work, "saved"));
    const notice = shell!.page.getByTestId("shelved-untitled-notice");
    await notice.filter({ hasText: '2 unsaved "Untitled" projects' }).waitFor({ timeout: 15_000 });
    await quit();

    await start();
    const { page } = shell!;
    assert.equal(await folder(), second);
    const offered = page.getByTestId("shelved-untitled-notice").filter({ hasText: 'An unsaved "Untitled" project is kept' });
    await offered.waitFor({ timeout: 15_000 });
    await projectSwitch(page, "open", () => offered.getByTestId("reopen-shelved-untitled").click());
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });
    assert.equal(await folder(), first);

    // Discard this one: the no-project screen lists the one that is left.
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await projectSwitch(page, "close", () => page.getByTestId("close-untitled").getByRole("button", { name: "Don't save" }).click());
    const listed = page.getByTestId("no-project").getByTestId("open-kept-untitled");
    await listed.filter({ hasText: "Untitled · 3 cuts" }).waitFor({ timeout: 15_000 });
    assert.equal(existsSync(first), false);
    await projectSwitch(page, "open", () => listed.click());
    await named(/^Untitled$/);
    assert.equal(await folder(), second);
    await open(path.join(work, "saved")); // so that quitting asks nothing
  });
});
