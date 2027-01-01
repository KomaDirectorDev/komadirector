// End-to-end Electron tests (assistant message box draft protection):
// real Electron shell + compiled React UI + real Python core with fake plugins and the scripted ACP test agent.
// Covers closing/reopening the dock (including a waiting first message), New/Open, quit, a failed start and a killed core.
// Windows stay off screen and never take focus (KOMADIRECTOR_TEST=1, test/launch.ts); native dialogs are stubbed.
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { Locator, Page, Route } from "playwright-core";
import { assistantDockSaved } from "../../test/assistant-dock.ts";
import { followingClient } from "../../test/current-opening.ts";
import { fetchRoute } from "../../test/fetch-route.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import { developmentCore } from "../src/core.ts";
import { clickMenu, until, writeImages } from "./app-driver.ts";
import { waitForQuit } from "./app-quit.ts";
import { type Launched, corePid, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const AGAIN_AFTER_MS = 1_000;
const DRAFT_LABEL = "the assistant message (Send)";

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

describe("assistant draft protection in Electron", { concurrency: 1 }, () => {
  let work: string;
  let images: string;
  let count = 0;

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-assistant-draft-")));
    images = path.join(work, "images");
    await writeImages(images, 2, "cut");
  });

  after(async () => {
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  async function withSavedApp(body: (t: Awaited<ReturnType<typeof openSaved>>) => Promise<void>): Promise<void> {
    const shell = await launch({ KOMADIRECTOR_CONFIG_DIR: path.join(work, `config-${(count += 1)}`) });
    try {
      await body(await openSaved(shell));
    } finally {
      await unrouteAndWait(shell.page);
      await shell.close({ allowForcedExit: true }).catch(() => undefined);
    }
  }

  async function openSaved(shell: Launched) {
    const { app, page } = shell;
    page.on("dialog", () => undefined);
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor({ timeout: 15_000 });
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> } };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint);
    const core = followingClient(endpoint);
    await call(core.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
    const savedFolder = path.join(work, `saved-${count}`);
    await call(core.api.POST("/project/create", { body: { folder: savedFolder } }));
    await page.getByTestId("project-name").filter({ hasText: path.basename(savedFolder) }).waitFor({ timeout: 15_000 });
    await call(core.api.POST("/cuts/import", { body: { folder: images } }));
    await clickMenu(app, "workspace.fill");
    await until(async () => (await call(core.api.GET("/project"))).project.gaps[0]?.gapClass ?? null, (c) => c !== null, "the gap's class");
    await until(async () => (await call(core.api.GET("/jobs"))).jobs, (jobs) => jobs.every((j) => j.state === "succeeded"), "the job to end");

    // Stub native message boxes so none can ever appear or take focus.
    await app.evaluate(({ dialog }) => {
      dialog.showMessageBox = (async () => ({ response: 0, checkboxChecked: false })) as typeof dialog.showMessageBox;
    });

    const child = app.process();
    const exited = new Promise<void>((resolve) => child.once("exit", () => resolve()));
    let asked = 0;
    const ask = async (request: () => Promise<void>): Promise<void> => {
      asked = (await shell.shellLog()).length;
      await request();
    };

    const openDock = async () => {
      if ((await page.getByTestId("assistant-dock").count()) === 0) {
        await page.getByTestId("assistant-indicator").click();
      }
      await page.getByTestId("assistant-input").waitFor({ timeout: 15_000 });
    };
    const closeDock = async () => {
      if ((await page.getByTestId("assistant-dock").count()) === 0) return;
      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-close").click();
      await page.getByTestId("assistant-dock").waitFor({ state: "detached", timeout: 10_000 });
    };

    await openDock();
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    await assistantDockSaved(core, "prompt.acp-custom"); // a test may kill the core next

    return {
      app,
      page,
      core,
      savedFolder,
      openDock,
      closeDock,
      input: page.getByTestId("assistant-input"),
      quit: () => ask(() => app.evaluate(({ app: a }) => { a.quit(); })),
      running: () => child.exitCode === null,
      ended: (ms = 20_000) => waitForQuit({ shellLog: shell.shellLog, state: shell.state, exited }, asked, { quit: ms }),
      says: (text: string | RegExp) =>
        page.locator("[data-testid=save-notice][data-kind=failed]").filter({ hasText: text }).waitFor({ timeout: 10_000 }),
    };
  }

  test("closing and reopening the dock keeps text, attachments, and a waiting first message", () => withSavedApp(async (t) => {
    await t.input.fill("draft across dock close ");
    await t.input.type("@cut001");
    await t.page.getByTestId("mention-option").first().click();
    await t.page.getByTestId("assistant-chip").first().waitFor({ timeout: 5_000 });

    await t.closeDock();
    await t.openDock();
    assert.equal(await t.input.inputValue(), "draft across dock close ");
    assert.equal(await t.page.getByTestId("assistant-chip").count(), 1);

    // Waiting first message survives dock close and delivers when the agent becomes ready
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const startAsked = t.page.waitForRequest("**/assistant/start", { timeout: 10_000 });
    await t.page.route("**/assistant/start", async (route) => {
      await gate;
      await route.continue();
    });
    try {
      await t.input.fill("hello");
      await t.input.press("Enter");
      await startAsked;

      await t.closeDock();
    } finally {
      await unrouteAndWait(t.page, release);
    }

    await t.openDock();
    await entries(t.page, "agent").first().waitFor({ timeout: 30_000 });
    await t.page.getByTestId("assistant-state").and(t.page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
    await t.input.and(t.page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
    assert.equal(await t.input.inputValue(), "");
  }));

  test("a first message comes back in front of newer text when the agent does not start, and the dock says why", () => withSavedApp(async (t) => {
    /** Sends `text` as the first message, changes the box while the start is held, then lets `start` go on. */
    const failedStart = async (text: string, newer: string, start: (route: Route) => Promise<void>) => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      const asked = t.page.waitForRequest("**/assistant/start", { timeout: 10_000 });
      await t.page.route("**/assistant/start", async (route) => {
        await gate;
        await start(route);
      });
      try {
        await t.input.fill(text);
        await t.input.press("Enter");
        await asked;
        await t.input.fill(newer);
      } finally {
        await unrouteAndWait(t.page, release);
      }
    };

    // The agent's program ends at once: the core reports the error in the status.
    const ending = [developmentCore(coreDir).python, "-c", "raise SystemExit(3)"];
    await failedStart("first message", "second message", (route) =>
      route.continue({ postData: JSON.stringify({ ...route.request().postDataJSON(), command: ending }) }));
    await t.page.getByTestId("assistant-error").waitFor({ timeout: 30_000 });
    await t.page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
    assert.equal(await t.input.inputValue(), "first message\nsecond message");

    // The core refuses the start itself, because an agent was started meanwhile.
    await t.input.fill("");
    await t.input.type("@cut001");
    await t.page.getByTestId("mention-option").first().click();
    await t.page.getByTestId("assistant-chip").first().waitFor({ timeout: 5_000 });
    await failedStart("third message", "fourth message", async (route) => {
      await call(t.core.api.POST("/assistant/start", { body: { command: JSON.parse(agentCommand) as string[] } }));
      await route.continue();
    });
    await t.page.getByTestId("assistant-send-error").filter({ hasText: "already running" }).waitFor({ timeout: 30_000 });
    assert.equal(await t.input.inputValue(), "third message\nfourth message");
    assert.equal(await t.page.getByTestId("assistant-chip").count(), 1, "no attachment twice");
    await t.page.getByTestId("assistant-state").and(t.page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
    assert.equal(await entries(t.page, "user").count(), 0, "nothing was sent");
    assert.equal(await t.input.inputValue(), "third message\nfourth message", "it comes back once");
  }));

  test("a killed core: the unsent text, its attachment and a message still being sent are in the box again", () => withSavedApp(async (t) => {
    let prompts = 0;
    t.page.on("request", (request) => {
      if (request.method() === "POST" && request.url().endsWith("/assistant/prompt")) prompts += 1;
    });
    /** Kills the core and waits until the shell has started another one and the same project shows again. */
    const killCore = async () => {
      const before = await corePid(t.app);
      assert.ok(before);
      process.kill(before, "SIGKILL");
      await until(() => corePid(t.app), (pid) => pid !== null && pid !== before, "another core", 30_000);
      await t.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
      await t.page.getByTestId("project-name").filter({ hasText: path.basename(t.savedFolder) }).waitFor({ timeout: 30_000 });
      await t.input.waitFor({ timeout: 30_000 });
    };
    const holds = (text: string) => until(() => t.input.inputValue(), (value) => value === text, "the unsent text in the box", 10_000);

    await t.input.fill("written before the crash ");
    await t.input.type("@cut001");
    await t.page.getByTestId("mention-option").first().click();
    await t.page.getByTestId("assistant-chip").first().waitFor({ timeout: 5_000 });
    await killCore();
    await holds("written before the crash ");
    assert.equal(await t.page.getByTestId("assistant-chip").count(), 1);
    assert.equal(prompts, 0);

    await t.page.getByTestId("assistant-new-thread").click();
    await t.page.getByTestId("assistant-state").and(t.page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    await t.page.route("**/assistant/prompt", async (route) => {
      await fetchRoute(route).catch(() => undefined); // the core is killed while fetching
      await gate;
      await route.abort("connectionreset").catch(() => undefined); // the core or request is already gone after killCore
    });
    try {
      await t.input.fill("hello");
      await t.page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      await t.input.press("Enter");
      await entries(t.page, "user").first().waitFor({ timeout: 30_000 });
      await t.input.fill("newer");
      await killCore();
      await t.page.getByTestId("assistant-send-error").filter({ hasText: "It may have reached the agent" }).waitFor({ timeout: 10_000 });
      await holds("hello\nnewer");
      assert.equal(await t.page.getByTestId("assistant-chip").count(), 1, "no attachment twice");
      assert.equal(prompts, 1, "never sent again by itself");
    } finally {
      await unrouteAndWait(t.page, release);
    }
  }));

  test("a killed core: quitting with another project open names the project of the kept text; quitting again exits", () => withSavedApp(async (t) => {
    await t.input.fill("kept while another project is open");
    const before = await corePid(t.app);
    assert.ok(before);
    // The page reads the next core's project only once another one is open there, so it never shows the first again.
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    await t.page.route(/\/project$/, async (route) => {
      if (route.request().method() === "GET") await gate;
      await route.continue().catch(() => undefined); // its core may be gone
    });
    const other = path.join(work, `other-${count}`);
    try {
      process.kill(before, "SIGKILL");
      await until(() => corePid(t.app), (pid) => pid !== null && pid !== before, "another core", 30_000);
      const endpoint = await until(() => t.page.evaluate(async () => {
        const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> } };
        return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
      }), (e) => e !== null, "the next core's endpoint", 30_000);
      await call(followingClient(endpoint!).api.POST("/project/create", { body: { folder: other } }));
    } finally {
      await unrouteAndWait(t.page, release);
    }
    await t.page.getByTestId("project-name").filter({ hasText: path.basename(other) }).waitFor({ timeout: 30_000 });
    await t.page.locator("[data-testid=assistant-input]:enabled").waitFor({ timeout: 30_000 });
    assert.equal(await t.input.inputValue(), "", "never in another project");

    await t.quit();
    await t.says(`Not applied yet, so not saved: the assistant message kept for the project "${path.basename(t.savedFolder)}". Do it again to leave without saving it.`);
    assert.equal(t.running(), true);
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  test("no core runs after too many crashes: quitting names the kept text; quitting again exits", () => withSavedApp(async (t) => {
    await t.input.fill("written before the last crash");
    // The shell starts a core again three times within a minute; after the fourth crash the core screen stays.
    for (let crash = 1; crash <= 4; crash += 1) {
      const before = await corePid(t.app);
      assert.ok(before);
      process.kill(before, "SIGKILL");
      if (crash === 4) break;
      await until(() => corePid(t.app), (pid) => pid !== null && pid !== before, "another core", 30_000);
      await t.page.locator("[data-testid=assistant-input]:enabled").waitFor({ timeout: 30_000 });
      await until(() => t.input.inputValue(), (value) => value === "written before the last crash", "the text in the box", 10_000);
    }
    await t.page.getByTestId("core-gate").getByTestId("core-message").filter({ hasText: "not restarting" }).waitFor({ timeout: 30_000 });

    await t.quit();
    await t.says(`Not applied yet, so not saved: the assistant message kept for the project "${path.basename(t.savedFolder)}". Do it again to leave without saving it.`);
    assert.equal(t.running(), true);
    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));

  // A quit that says no project is open would be refused by the core, and the text would be gone with the window.
  for (const then of ["quitting again while Restart core is under way", "quitting again"] as const) {
    test(`a core that fails its health check: quitting names the kept text; ${then} exits`, () => withSavedApp(async (t) => {
      await t.input.fill("written before the core died");
      const before = await corePid(t.app);
      assert.ok(before);
      await t.page.route("**/health", (route) => route.abort("failed"));
      process.kill(before, "SIGKILL");
      const gate = t.page.getByTestId("core-gate");
      await gate.getByTestId("core-reconnect").waitFor({ timeout: 30_000 });
      await gate.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 10_000 });

      await t.quit();
      await t.says(`Not applied yet, so not saved: the assistant message kept for the project "${path.basename(t.savedFolder)}". Do it again to leave without saving it.`);
      assert.equal(t.running(), true);
      await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
      if (then !== "quitting again") {
        await gate.getByTestId("core-restart").click();
        await gate.getByTestId("core-state").filter({ hasText: /^(stopped|starting)$/ }).waitFor({ timeout: 10_000 });
      }
      await t.quit();
      await t.ended(30_000);
    }));
  }

  test("New stops once for unsent text; doing it again switches with an empty box", () => withSavedApp(async (t) => {
    await t.input.fill("unsent before new");
    await clickMenu(t.app, "project.new");
    await t.says(`Not applied yet, so not saved: ${DRAFT_LABEL}. Do it again to leave without saving it.`);
    assert.equal(await t.input.inputValue(), "unsent before new");

    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await projectSwitch(t.page, "untitled", () => clickMenu(t.app, "project.new"));
    await t.page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    assert.equal(await t.input.inputValue(), "", "new project starts with an empty assistant box");
  }));

  test("quit stops once for unsent text; quitting again exits cleanly", () => withSavedApp(async (t) => {
    await t.input.fill("unsent before quit");
    await t.quit();
    await t.says(`Not applied yet, so not saved: ${DRAFT_LABEL}. Do it again to leave without saving it.`);
    assert.equal(t.running(), true);
    assert.equal(await t.input.inputValue(), "unsent before quit");

    await t.page.waitForTimeout(AGAIN_AFTER_MS + 100);
    await t.quit();
    await t.ended();
  }));
});
