// End-to-end Electron tests (conversation-only untitled projects) and (Don't save
// with a file held open). Runs the built Electron shell + compiled React UI + real Python core
// with fake plugins and the scripted ACP test agent. Windows stay off screen (KOMADIRECTOR_TEST=1).
import { call, type CoreClient } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, open as openFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";
import type { Locator, Page } from "playwright-core";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { developmentCore } from "../src/core.ts";
import { stubOpenDialog, writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

describe("conversation-only untitled and Don't save warning", () => {
  let work: string;
  let savedDir: string;
  let shell: Launched | null = null;
  let client: CoreClient;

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
  }

  async function quit(): Promise<void> {
    if (!shell) return;
    await shell.close();
    shell = null;
  }

  const named = (name: RegExp) => shell!.page.getByTestId("project-name").filter({ hasText: name }).waitFor({ timeout: 15_000 });
  const folder = async () => (await call(client.api.GET("/project"))).folder;

  async function openProject(target: string, expectedName = path.basename(target)): Promise<void> {
    await stubOpenDialog(shell!.app, [target]);
    const { page } = shell!;
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await named(new RegExp(`^${expectedName}$`));
  }

  /** Sends the first message to the scripted agent, which starts it. */
  async function firstMessage(page: Page, text: string): Promise<void> {
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-agent-select").waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    await page.getByTestId("assistant-input").fill(text);
    await page.getByTestId("assistant-input").press("Enter");
  }

  beforeEach(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-untitled-discard-")));
    savedDir = path.join(work, "saved");
    await start();
    await named(/^Untitled$/);
    await call(client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
    // Create a saved project so Recent has an entry, then open a fresh Untitled project.
    await call(client.api.POST("/project/create", { body: { folder: savedDir } }));
    await named(/^saved$/);
    await call(client.api.POST("/project/untitled", { body: {} }));
    await named(/^Untitled$/);
  });

  afterEach(async () => {
    if (shell) {
      shell.page.on("dialog", () => undefined);
      await shell.app.evaluate(({ dialog }) => {
        dialog.showMessageBox = (async (...args: unknown[]) => {
          const options = args.at(-1) as { buttons?: string[] };
          const discard = options.buttons?.indexOf("Don't save") ?? -1;
          return { response: discard >= 0 ? discard : 0, checkboxChecked: false };
        }) as typeof dialog.showMessageBox;
      }).catch(() => undefined);
      await shell.close({ allowForcedExit: true }).catch(() => undefined);
      shell = null;
    }
    await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("conversation-only Untitled asks on New, stays kept on Open, and reopens with its conversation", async () => {
    const { page } = shell!;
    const untitledFolder = await folder();

    // Hold a conversation with the scripted ACP agent without importing any cuts.
    await firstMessage(page, "hello");
    await page.getByTestId("assistant-agent").filter({ hasText: "Fake agent 0.0.1" }).waitFor({ timeout: 30_000 });
    await entries(page, "agent").first().waitFor({ timeout: 30_000 });
    await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
    await page.getByTestId("assistant-input").and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });

    // New must ask Save as / Don't save / Cancel rather than discarding silently.
    await page.getByRole("button", { name: "New…", exact: true }).click();
    await page.getByTestId("close-untitled").waitFor({ timeout: 10_000 });
    await page.getByTestId("close-untitled").getByRole("button", { name: "Cancel" }).click();
    await page.getByTestId("close-untitled").waitFor({ state: "hidden", timeout: 10_000 });

    // Open the saved project: the conversation-only untitled project is shelved and kept.
    await openProject(savedDir);
    assert.equal(existsSync(untitledFolder), true, "conversation-only untitled folder must stay on disk");
    await page.getByTestId("shelved-untitled-notice").waitFor({ timeout: 15_000 });
    await quit();

    // Relaunch: opens the conversation-only untitled project ahead of Recent, with its thread intact.
    await start();
    await named(/^Untitled$/);
    assert.equal(await folder(), untitledFolder);
    const threads = await call(client.api.GET("/assistant/threads"));
    assert.equal(threads.threads.length, 1, "conversation must still be reachable after relaunch");
    await openProject(savedDir); // so quitting asks nothing
  });

  test("leaving in the first answer, reopening and New at once asks and keeps the conversation", async () => {
    const { page } = shell!;
    const untitledFolder = await folder();
    await firstMessage(page, "wait"); // the agent answers only when it is cancelled
    await page.getByTestId("assistant-state").and(page.locator("[data-state=busy]")).waitFor({ timeout: 30_000 });
    await entries(page, "user").first().waitFor({ timeout: 30_000 });
    await page.getByTestId("assistant-input").and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });

    // The core gives the agent's session up to 10 s to end after this: all of the rest happens meanwhile.
    await openProject(savedDir);
    await projectSwitch(page, "open", () => page.getByTestId("reopen-shelved-untitled").click());
    await named(/^Untitled$/);
    assert.equal(await folder(), untitledFolder);
    await page.getByRole("button", { name: "New…", exact: true }).click();
    const question = page.getByTestId("close-untitled");
    await question.waitFor({ timeout: 10_000 });
    assert.equal(existsSync(untitledFolder), true, "the untitled folder must stay on disk");
    await question.getByRole("button", { name: "Cancel" }).click();
    await question.waitFor({ state: "hidden", timeout: 10_000 });

    const { threads } = await call(client.api.GET("/assistant/threads"));
    assert.deepEqual(threads.map((t) => t.messages), [1], "the message must be in the project's history");
    await openProject(savedDir); // so quitting asks nothing
  });

  test("Don't save with a file held open warns and keeps the project in the kept list", async () => {
    const { page } = shell!;
    const files = await writeImages(path.join(work, "cuts"), 2, "cut");
    await call(client.api.POST("/cuts/import", { body: { files } }));
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });

    const view = await call(client.api.GET("/project"));
    const untitledFolder = view.folder;
    const cutFile = path.join(untitledFolder, view.project.cuts[0]!.src);

    // Hold a file inside the untitled project folder open so Windows refuses the folder rename.
    const handle = await openFile(cutFile, "r");
    try {
      // Case 1: New -> Don't save shows the discard warning banner and keeps the folder in the kept list.
      await page.getByRole("button", { name: "New…", exact: true }).click();
      await page.getByTestId("close-untitled").waitFor({ timeout: 10_000 });
      await projectSwitch(page, "untitled", () =>
        page.getByTestId("close-untitled").getByRole("button", { name: "Don't save" }).click(),
      );
      const newWarning = page.getByTestId("discard-warning");
      await newWarning.waitFor({ timeout: 15_000 });
      assert.match((await newWarning.textContent()) ?? "", /kept/i);
      assert.equal(existsSync(untitledFolder), true, "undiscardable project must stay on disk");
      const keptAfterNew = (await call(client.api.GET("/project/untitled/kept"))).projects.map((p) => p.folder);
      assert.ok(keptAfterNew.includes(untitledFolder), "kept list must include the project");
      await page.getByTestId("dismiss-discard-warning").click();
      await newWarning.waitFor({ state: "hidden", timeout: 5_000 });

      // Case 2: Reopen it, then Close -> Don't save shows the warning banner on the no-project screen.
      await openProject(untitledFolder, "Untitled");
      await page.getByRole("button", { name: "Close", exact: true }).click();
      await page.getByTestId("close-untitled").waitFor({ timeout: 10_000 });
      await projectSwitch(page, "close", () =>
        page.getByTestId("close-untitled").getByRole("button", { name: "Don't save" }).click(),
      );
      const closeWarning = page.getByTestId("discard-warning");
      await closeWarning.waitFor({ timeout: 15_000 });
      assert.match((await closeWarning.textContent()) ?? "", /kept/i);
      assert.equal(existsSync(untitledFolder), true, "undiscardable project must stay on disk after Close");
      await page.getByTestId("no-project").getByTestId("open-kept-untitled").first().waitFor({ timeout: 15_000 });
    } finally {
      await handle.close();
    }
  });

  test("(C3): native close Don't save with a file held open shows the warning dialog and keeps the project", async () => {
    const { app, page } = shell!;
    page.on("dialog", () => undefined);
    const files = await writeImages(path.join(work, "native-cuts"), 2, "cut");
    await call(client.api.POST("/cuts/import", { body: { files } }));
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });

    const view = await call(client.api.GET("/project"));
    const untitledFolder = view.folder;
    const cutFile = path.join(untitledFolder, view.project.cuts[0]!.src);

    interface Box {
      type?: string | undefined;
      message: string;
      detail?: string | undefined;
      buttons?: string[] | undefined;
    }
    interface PromptGlobal {
      __boxes: Box[];
      __answers: number[];
    }

    const boxesFile = path.join(work, "native-boxes.json");
    // Stub native message boxes (no visible dialog): 1 = Don't save, 0 = OK on the warning.
    // Record to disk inside the stub so exiting right after the second dialog cannot race a read.
    await app.evaluate(({ dialog }, params) => {
      const fs = process.getBuiltinModule("node:fs") as typeof import("node:fs");
      const g = globalThis as unknown as PromptGlobal;
      g.__boxes = [];
      g.__answers = [...params.queued];
      dialog.showMessageBox = (async (...args: unknown[]) => {
        const options = (args.length > 1 ? args[1] : args[0]) as Box;
        g.__boxes.push({ type: options.type, message: options.message, detail: options.detail, buttons: options.buttons });
        fs.writeFileSync(params.boxesFile, JSON.stringify(g.__boxes), "utf-8");
        return { response: g.__answers.shift() ?? 0, checkboxChecked: false };
      }) as typeof dialog.showMessageBox;
    }, { queued: [1, 0], boxesFile });

    const handle = await openFile(cutFile, "r");
    try {
      const exited = new Promise<void>((resolve) => app.process().once("exit", () => resolve()));
      await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });
      await Promise.race([
        exited,
        new Promise((_, reject) => setTimeout(() => reject(new Error("window did not close after native warning")), 20_000)),
      ]);
      await shell!.close(); // the app is gone: this removes its folders
      shell = null;
      const { readFileSync } = await import("node:fs");
      const shown = JSON.parse(readFileSync(boxesFile, "utf-8")) as Box[];
      assert.equal(shown.length >= 2, true, `expected close prompt and warning dialog, got: ${JSON.stringify(shown)}`);
      assert.equal(shown[1]?.type, "warning");
      assert.match(shown[1]?.message ?? "", /could not be discarded/);
      assert.match(shown[1]?.detail ?? "", /kept/i);
      assert.equal(existsSync(untitledFolder), true, "undiscardable project must stay on disk after native close");
    } finally {
      await handle.close();
    }
  });
});
