// Cross-feature real-Electron end-to-end tests guarding cross-feature regressions
//. Runs the built Electron shell + compiled React UI + real Python core
// with fake plugins and the scripted ACP test agent (no real AI or network calls).
//
// The window stays off screen and never steals focus (KOMADIRECTOR_TEST=1, test/launch.ts).
import { type CoreClient, call, createCoreClient } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import { fetchRoute } from "../../test/fetch-route.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { Locator, Page, Request, Response, Route } from "playwright-core";
import { developmentCore } from "../src/core.ts";
import { isAlive, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, cspViolations, type Launched, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

async function readEndpoint(page: Page): Promise<{ baseUrl: string; token: string } | null> {
  return page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint?: { baseUrl: string; token: string } | null } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint ?? null;
  });
}

async function readyClient(page: Page): Promise<CoreClient> {
  await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
  await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  const endpoint = await readEndpoint(page);
  assert.ok(endpoint, "core endpoint must be ready");
  return followingClient(endpoint);
}

async function sendPrompt(page: Page, text: string): Promise<void> {
  await page.getByTestId("assistant-input").and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
  await page.getByTestId("assistant-input").fill(text);
  await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
  await page.getByTestId("assistant-input").press("Enter");
}

async function waitIdle(page: Page): Promise<void> {
  await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 60_000 });
  await page.getByTestId("assistant-input").and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
}

async function waitTurn(page: Page, text: string): Promise<void> {
  const replies = await entries(page, "agent").count();
  await sendPrompt(page, text);
  await entries(page, "agent").nth(replies).waitFor({ timeout: 60_000 });
  await waitIdle(page);
}

/** A retired opening discards late results, so a missing record alone cannot tell us if a job ended. */
async function recordedState(folder: string, jobId: string): Promise<string | null> {
  const file = path.join(folder, "runs", `${jobId}.json`);
  if (!existsSync(file)) return null;
  return (JSON.parse(await readFile(file, "utf-8")) as { state: string }).state;
}

async function settleJobs(client: CoreClient): Promise<void> {
  await until(
    async () => (await call(client.api.GET("/jobs"))).jobs.filter((j) => j.state === "queued" || j.state === "running").length,
    (n) => n === 0,
    "all background jobs to settle",
    30_000,
  );
}

describe("cross-feature regressions (B1–B5)", () => {
  let shell: Launched;
  let client: CoreClient;
  let work: string;
  let projectA: string;
  let projectB: string;

  const windowTitle = () => shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]?.getTitle() ?? "");
  const hasFocus = () => shell.app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null);
  const hasPrivateOutput = (id: string) => existsSync(path.join(work, "config", "jobs", id));

  async function importTwoCuts(dirName: string): Promise<string[]> {
    const { app, page } = shell;
    const files = await writeImages(path.join(work, dirName), 2, dirName);
    await stubOpenDialog(app, files);
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });
    return (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
  }

  before(async () => {
    // realpath resolves Windows 8.3 short paths and macOS /var -> /private/var to match the core's paths.
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-cross-feature-")));
    projectA = path.join(work, "project-a");
    projectB = path.join(work, "project-b");
    shell = await launch({
      KOMADIRECTOR_CONFIG_DIR: path.join(work, "config"),
      // Ensure GEMINI_API_KEY is absent from the core's environment for B1.
      GEMINI_API_KEY: "",
    });
    client = await readyClient(shell.page);
    await call(client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
  });

  after(async () => {
    if (client) await call(client.api.POST("/assistant/stop")).catch(() => undefined);
    if (client) await call(client.api.POST("/jobs/resume")).catch(() => undefined);
    const pid = shell ? await corePid(shell.app).catch(() => null) : null;
    if (shell) {
      // A failed Save as leaves a dirty test project. Let the shell handle beforeunload and
      // answer its native discard prompt so teardown does not hang behind the original failure.
      shell.page.on("dialog", () => undefined);
      await shell.app.evaluate(({ dialog }) => {
        dialog.showMessageBox = (async (...args: unknown[]) => {
          const options = args.at(-1) as { buttons?: string[] };
          const discard = options.buttons?.indexOf("Don't save") ?? -1;
          return { response: discard >= 0 ? discard : 0, checkboxChecked: false };
        }) as typeof dialog.showMessageBox;
      });
      await shell.close();
    }
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    if (pid !== null) {
      await until(async () => !isAlive(pid), (dead) => dead, `core pid ${pid} to exit`, 10_000);
    }
  });

  // ---------------------------------------------------------------- 2. Save as
  test("Save as from an untitled project keeps assistant session, transcript, mode, grants and thread history", async () => {
    const { app, page } = shell;
    const [c1, c2] = await importTwoCuts("cuts-a");
    assert.ok(c1 && c2);
    const untitledFolder = (await call(client.api.GET("/project"))).folder;
    assert.equal((await call(client.api.GET("/project"))).untitled, true);

    // Start the scripted ACP agent, send a message, grant Always-allow, and set mode to accept_edits.
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    await sendPrompt(page, "hello");
    await page.getByTestId("assistant-agent").filter({ hasText: "Fake agent 0.0.1" }).waitFor({ timeout: 30_000 });
    await entries(page, "agent").first().waitFor({ timeout: 30_000 });
    await waitIdle(page);

    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: c1, before: c2, text: "mist" })}`);
    await page.getByTestId("approval-always").click({ timeout: 30_000 });
    await waitIdle(page);

    await page.getByTestId("assistant-mode").selectOption("accept_edits");
    await until(async () => (await call(client.api.GET("/assistant"))).mode, (m) => m === "accept_edits", "accept_edits mode");
    const threadId = (await call(client.api.GET("/assistant"))).threadId;
    assert.ok(threadId, "assistant must have an active thread before Save as");

    // Save the untitled project into projectA while the assistant session is active.
    await stubSaveDialog(app, projectA);
    await page.getByTestId("save-as").click();
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    assert.equal(existsSync(untitledFolder), true, "copy-only Save as keeps original untitled folder intact");
    assert.equal(existsSync(path.join(untitledFolder, ".komadirector-saved.json")), true, "original untitled folder is marked saved");
    assert.equal((await call(client.api.GET("/project"))).folder, projectA);
    assert.equal((await call(client.api.GET("/project"))).untitled, false);

    // Session, transcript, mode and Always-allow grant all survive Save as.
    const status = await call(client.api.GET("/assistant"));
    assert.equal(status.state, "ready", "assistant session stays running across Save as");
    assert.equal(status.threadId, threadId, "same thread id after Save as");
    assert.equal(status.mode, "accept_edits", "permission mode stays accept_edits");
    assert.equal(await page.getByTestId("assistant-mode").inputValue(), "accept_edits");
    assert.equal(await entries(page, "user").first().textContent(), "hello");
    assert.equal(await entries(page, "agent").first().textContent(), "Hello");

    // Always-allow on set_gap_prompt still auto-approves without prompting.
    await waitTurn(page, `tool set_gap_prompt ${JSON.stringify({ after: c1, before: c2, text: "fog" })}`);
    assert.equal(await entries(page, "approval").last().getAttribute("data-status"), "auto");
    assert.equal(await page.getByTestId("approval-allow").count(), 0);

    // Thread history moved to the new project folder.
    const threads = await call(client.api.GET("/assistant/threads"));
    assert.ok(threads.threads.some((t) => t.id === threadId), "thread history moved to project-a");

    // Return to manual mode for the B2 tests.
    await page.getByTestId("assistant-mode").selectOption("manual");
    await until(async () => (await call(client.api.GET("/assistant"))).mode, (m) => m === "manual", "manual mode");
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 1. Project switch & assistant grants
  test("project switches (New, Open, Close + Recent) stop the assistant and revoke Allow-once / Always-allow", async () => {
    const { app, page } = shell;
    const idsA = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
    assert.equal(idsA.length, 2);

    // Grant Allow-once on reorder_cuts and confirm Always-allow on set_gap_prompt is active.
    await sendPrompt(page, `tool reorder_cuts ${JSON.stringify({ order: [idsA[1], idsA[0]] })}`);
    await page.getByTestId("approval-allow").click({ timeout: 30_000 });
    await waitIdle(page);
    await waitTurn(page, `tool set_gap_prompt ${JSON.stringify({ after: idsA[1], before: idsA[0], text: "still-auto" })}`);
    assert.equal(await entries(page, "approval").last().getAttribute("data-status"), "auto");

    // 1) New project creates an untitled project, stops the agent, clears the transcript, and revokes Always-allow.
    await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    assert.equal(await entries(page, "user").count(), 0, "transcript cleared on New");

    // Save as projectB so later tests can open it again.
    await stubSaveDialog(app, projectB);
    await page.getByTestId("save-as").click();
    await page.getByTestId("project-name").filter({ hasText: /^project-b$/ }).waitFor({ timeout: 15_000 });

    const idsB = await importTwoCuts("cuts-b");
    assert.equal(idsB.length, 2);
    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: idsB[0], before: idsB[1], text: "b-rain" })}`);
    await page.getByTestId("approval-always").click({ timeout: 30_000 });
    await waitIdle(page);
    // Confirm Always-allow is active in projectB before switching via Open.
    await waitTurn(page, `tool set_gap_prompt ${JSON.stringify({ after: idsB[0], before: idsB[1], text: "b-snow" })}`);
    assert.equal(await entries(page, "approval").last().getAttribute("data-status"), "auto");

    // 2) Open project stops the agent, clears the transcript, and revokes Always-allow.
    await stubOpenDialog(app, [projectA]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    assert.equal(await entries(page, "user").count(), 0, "transcript cleared on Open");

    const currentA = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: currentA[0], before: currentA[1], text: "a-again" })}`);
    await page.getByTestId("approval-always").click({ timeout: 30_000 });
    await waitIdle(page);

    // 3) Close stops the agent; reopening from Recent asks for approval again.
    await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    await until(async () => (await call(client.api.GET("/assistant"))).state, (s) => s === "stopped", "assistant stopped on Close");

    await projectSwitch(page, "open", () => page.getByTestId("no-project").getByRole("button", { name: projectA }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: currentA[0], before: currentA[1], text: "after-recent" })}`);
    await page.getByTestId("approval-deny").click({ timeout: 30_000 });
    await waitIdle(page);

    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-dock").waitFor({ state: "detached" });
    assert.equal(await hasFocus(), false);
  });

  test("B2: Auto mode does not carry over across project switches (New, Open, Close + Recent)", async () => {
    const { app, page } = shell;
    const modeSelect = page.getByTestId("assistant-mode");
    const storedMode = async () => (await call(client.api.GET("/settings"))).values["assistant.mode"];
    const chooseAuto = async () => {
      await modeSelect.selectOption("auto");
      await until(storedMode, (m) => m === "auto", "assistant.mode setting to be auto");
    };
    const expectManual = async (after: string) => {
      await until(storedMode, (m) => m === "manual", `assistant.mode setting back to manual after ${after}`);
      assert.equal((await call(client.api.GET("/assistant"))).mode, "manual", `core mode is manual after ${after}`);
      await until(() => modeSelect.inputValue(), (v) => v === "manual", `dock shows Manual after ${after}`);
    };
    // An agent started in Auto mode in project A.
    await page.getByTestId("assistant-indicator").click();
    await chooseAuto();
    await sendPrompt(page, "hello");
    await entries(page, "agent").filter({ hasText: /^Hello$/ }).waitFor({ timeout: 30_000 });
    await waitIdle(page);
    assert.equal((await call(client.api.GET("/assistant"))).mode, "auto", "agent started in Auto");

    // 1) New: the new untitled project starts in Manual.
    await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    await expectManual("New");

    // 2) Open.
    await chooseAuto();
    await stubOpenDialog(app, [projectA]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await expectManual("Open");

    // 3) Close, then reopen from Recent: the agent asks before changing the project again.
    await chooseAuto();
    await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    await until(storedMode, (m) => m === "manual", "assistant.mode setting back to manual after Close");
    await projectSwitch(page, "open", () => page.getByTestId("no-project").getByRole("button", { name: projectA }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await expectManual("Close and reopen");

    const [a1, a2] = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: a1, before: a2, text: "not-auto" })}`);
    await page.getByTestId("approval-deny").click({ timeout: 30_000 });
    await waitIdle(page);
    assert.equal((await call(client.api.GET("/assistant"))).mode, "manual");

    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-dock").waitFor({ state: "detached" });
    assert.equal(await hasFocus(), false);
  });

  test("B2: Auto and Accept edits belong to one project session: late requests and answers, Close only, Accept edits", async () => {
    const { app, page } = shell;
    const modeSelect = page.getByTestId("assistant-mode");
    const modeUrl = "**/settings/values/assistant.mode";
    const storedMode = async () => (await call(client.api.GET("/settings"))).values["assistant.mode"];
    const coreMode = async () => (await call(client.api.GET("/assistant"))).mode;
    const isModeWrite = (r: Response) => r.url().endsWith("/settings/values/assistant.mode") && r.request().method() === "PUT";
    const expectManual = async (after: string) => {
      await until(storedMode, (m) => m === "manual", `assistant.mode setting manual after ${after}`);
      assert.equal(await coreMode(), "manual", `core mode is manual after ${after}`);
      await until(() => modeSelect.inputValue(), (v) => v === "manual", `dock shows Manual after ${after}`);
    };
    // Holds the dock's next mode write: before it reaches the core ("request"), or after the core answered
    // and before the UI sees the answer ("answer"). Stands in for a slow request around a project switch.
    const holdModeWrite = async (stage: "request" | "answer") => {
      let release = () => {};
      const gate = new Promise<void>((resolve) => { release = resolve; });
      let reached = () => {};
      const arrived = new Promise<void>((resolve) => { reached = resolve; });
      let used = false;
      const handler = async (route: Route) => {
        if (used || route.request().method() !== "PUT") return route.fallback();
        used = true;
        if (stage === "answer") {
          const response = await fetchRoute(route);
          reached();
          await gate;
          await route.fulfill({ response });
        } else {
          reached();
          await gate;
          await route.continue();
        }
      };
      await page.route(modeUrl, handler);
      return { arrived, release };
    };
    // The next change the agent asks for needs the user's approval (it is not Auto or Accept edits).
    const expectApprovalAsked = async (text: string) => {
      const [c1, c2] = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
      await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: c1, before: c2, text })}`);
      await page.getByTestId("approval-deny").click({ timeout: 30_000 });
      await waitIdle(page);
      assert.equal(await coreMode(), "manual", `agent runs in Manual (${text})`);
      await call(client.api.POST("/assistant/stop"));
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    };
    const projectF = path.join(work, "project-f");

    await page.getByTestId("assistant-indicator").click();
    await expectManual("the previous test");

    // 1) Accept edits is reset on a switch like Auto.
    await modeSelect.selectOption("accept_edits");
    await until(storedMode, (m) => m === "accept_edits", "assistant.mode setting accept_edits");
    await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    await expectManual("New from Accept edits");
    await importTwoCuts("cuts-e");
    await expectApprovalAsked("after-accept-edits");

    // 2) A late request: Auto chosen in project E reaches the core only after Open switched to project A.
    //    The core refuses it (409, it names E's session), so A stays in Manual.
    const lateRequest = await holdModeWrite("request");
    try {
      await modeSelect.selectOption("auto");
      await lateRequest.arrived;
      await stubOpenDialog(app, [projectA]);
      await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
      const refused = page.waitForResponse(isModeWrite);
      lateRequest.release();
      assert.equal((await refused).status(), 409, "the core refuses a mode chosen for a project no longer open");
    } finally {
      await unrouteAndWait(page, lateRequest.release);
    }
    await expectManual("a late Auto request from the previous project");
    await expectApprovalAsked("after-late-request");

    // 3) A late answer: the core took Auto in project A, then New reset it; the UI must not show the old
    //    answer's Auto, and the agent started from the dock runs in Manual.
    const lateAnswer = await holdModeWrite("answer");
    try {
      await modeSelect.selectOption("auto");
      await lateAnswer.arrived;
      // The UI rereads the settings after New (settings.changed); the old answer must arrive after that.
      const rereadManual = async (r: Response) => {
        if (!r.url().endsWith("/settings") || r.request().method() !== "GET" || r.status() !== 200) return false;
        const view = (await r.json().catch(() => null)) as { values?: Record<string, unknown> } | null;
        return view?.values?.["assistant.mode"] === "manual";
      };
      const reread = page.waitForResponse(rereadManual);
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      await reread;
      await new Promise((r) => setTimeout(r, 300));
      const answered = page.waitForResponse(isModeWrite);
      lateAnswer.release();
      assert.equal((await answered).status(), 200);
    } finally {
      await unrouteAndWait(page, lateAnswer.release);
    }
    await new Promise((r) => setTimeout(r, 500));
    await expectManual("a late Auto answer from the previous project");
    // A client that still holds project A's Auto and starts an agent with it gets a Manual agent.
    const stale = await call(client.api.POST("/assistant/start", { body: { command: JSON.parse(agentCommand) as string[], mode: "auto" } }));
    assert.equal(stale.mode, "manual", "a start with a mode cached from the previous project runs in Manual");
    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    await importTwoCuts("cuts-f");
    await expectApprovalAsked("after-late-answer");
    // Save as projectF so step 4 can test Close + Recent on a saved project.
    await stubSaveDialog(app, projectF);
    await page.getByTestId("save-as").click();
    await page.getByTestId("project-name").filter({ hasText: /^project-f$/ }).waitFor({ timeout: 15_000 });

    // 4) Close only: Auto chosen in project F, the request still on its way when Close is clicked.
    const closing = await holdModeWrite("request");
    try {
      await modeSelect.selectOption("auto");
      await closing.arrived;
      await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
      await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
      const refusedAfterClose = page.waitForResponse(isModeWrite);
      closing.release();
      assert.equal((await refusedAfterClose).status(), 409, "the core refuses a mode chosen before Close");
    } finally {
      await unrouteAndWait(page, closing.release);
    }
    await until(storedMode, (m) => m === "manual", "assistant.mode manual after Close");
    assert.equal(await coreMode(), "manual", "core mode is manual after Close");
    await projectSwitch(page, "open", () => page.getByTestId("no-project").getByRole("button", { name: projectF }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-f$/ }).waitFor({ timeout: 15_000 });
    await expectManual("Close and reopen");
    await expectApprovalAsked("after-close");

    // The tests after this one expect project A open.
    await stubOpenDialog(app, [projectA]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-dock").waitFor({ state: "detached" });
    assert.equal(await hasFocus(), false);
  });

  test("Auto and Accept edits need the session they were chosen in: No Project, a queued choice, ordered live writes, a late start answer, a queued click", async () => {
    const { app, page } = shell;
    const modeSelect = page.getByTestId("assistant-mode");
    const storedMode = async () => (await call(client.api.GET("/settings"))).values["assistant.mode"];
    const coreMode = async () => (await call(client.api.GET("/assistant"))).mode;
    const expectManual = async (after: string) => {
      await until(storedMode, (m) => m === "manual" || m === undefined, `assistant.mode setting manual after ${after}`);
      assert.equal(await coreMode(), "manual", `core mode is manual after ${after}`);
      await until(() => modeSelect.inputValue(), (v) => v === "manual", `dock shows Manual after ${after}`);
    };
    // Holds the next PUT to `url` before it reaches the core.
    const holdRequest = async (url: string) => {
      let release = () => {};
      const gate = new Promise<void>((resolve) => { release = resolve; });
      let reached = () => {};
      const arrived = new Promise<void>((resolve) => { reached = resolve; });
      let used = false;
      const handler = async (route: Route) => {
        if (used || route.request().method() !== "PUT") return route.fallback();
        used = true;
        reached();
        await gate;
        await route.continue();
      };
      await page.route(url, handler);
      return { arrived, release };
    };
    const expectApprovalAsked = async (text: string) => {
      const [c1, c2] = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
      await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: c1, before: c2, text })}`);
      await page.getByTestId("approval-deny").click({ timeout: 30_000 });
      await waitIdle(page);
      assert.equal(await coreMode(), "manual", `agent runs in Manual (${text})`);
      await call(client.api.POST("/assistant/stop"));
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    };
    // A client that names no opening, like an older client: strict W refuses it (428) before anything.
    const headerless = createCoreClient(client.endpoint);
    const unscopedAuto = async () => [
      (await headerless.api.PUT("/settings/values/{key}", { params: { path: { key: "assistant.mode" } }, body: "auto" as never })).response.status,
      (await headerless.api.PUT("/assistant/mode", { body: { mode: "auto" } })).response.status,
      (await headerless.api.PUT("/assistant/auto-approve", { body: { on: true } })).response.status,
    ];

    await page.getByTestId("assistant-indicator").click();
    await expectManual("the previous test");

    // 1) B1: no project open. The dock does not offer Auto or Accept edits, and a write without the open
    //    project's session (an older client, or one made on this screen) is refused, now and once A opens.
    await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    for (const m of ["auto", "accept_edits"]) {
      assert.equal(await modeSelect.locator(`option[value=${m}]`).isDisabled(), true, `${m} is not offered with no project`);
    }
    assert.deepEqual(await unscopedAuto(), [428, 428, 428], "no permissive mode with no project open");
    await projectSwitch(page, "open", () => page.getByTestId("no-project").getByRole("button", { name: projectA }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    assert.deepEqual(await unscopedAuto(), [428, 428, 428], "no permissive mode without the open project's opening");
    await expectManual("unscoped Auto writes");
    await expectApprovalAsked("after-unscoped-auto");

    // 2) B2: a choice made in A that reaches the core only after New switched to an untitled project carries
    //    A's session (captured when the user chose), never the new one's: it is refused and New stays Manual.
    const isModeWrite = (r: Response) => r.url().endsWith("/settings/values/assistant.mode") && r.request().method() === "PUT";
    const sessionA = (await call(client.api.GET("/project"))).session;
    const held = await holdRequest("**/settings/values/assistant.mode");
    try {
      await modeSelect.selectOption("accept_edits");
      await held.arrived;
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      const lateA = page.waitForResponse(isModeWrite);
      held.release();
      const lateAResponse = await lateA;
      assert.deepEqual([lateAResponse.status(), lateAResponse.request().headers()["x-project-opening"]], [409, sessionA]);
    } finally {
      await unrouteAndWait(page, held.release);
    }
    await expectManual("a choice made in A and sent after New");
    await importTwoCuts("cuts-g");
    await expectApprovalAsked("after-late-choice");

    // 3) While the next project's settings are still being read, the dock never shows the previous project's
    //    optimistic Auto: it shows Manual until that project's own state arrives.
    const heldAuto = await holdRequest("**/settings/values/assistant.mode");
    let releaseReads = () => {};
    try {
      await modeSelect.selectOption("auto");
      await heldAuto.arrived;
      assert.equal(await modeSelect.inputValue(), "auto", "G shows its own choice at once");
      const readsGate = new Promise<void>((resolve) => { releaseReads = resolve; });
      const holdReads = async (route: Route) => {
        if (route.request().method() !== "GET") return route.fallback();
        await readsGate;
        await route.continue();
      };
      await page.route("**/settings", holdReads);
      await stubOpenDialog(app, [projectA]);
      await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
      await new Promise((r) => setTimeout(r, 300));
      assert.equal(await modeSelect.inputValue(), "manual", "A shows Manual, not G's Auto, while its settings are read");
      releaseReads();
      const refusedG = page.waitForResponse(isModeWrite);
      heldAuto.release();
      assert.equal((await refusedG).status(), 409, "G's Auto is refused in A");
    } finally {
      await unrouteAndWait(page, [releaseReads, heldAuto.release]);
    }
    await expectManual("G's Auto held over Open");

    // 4) Downgrades always win: with an agent running, an older Auto stays held while Manual is chosen. Manual
    //    goes through at once (it does not wait for the older reply), the core applies it to the running agent
    //    and keeps it for the next thread, and the older Auto, which named the revision before Manual, is refused.
    await modeSelect.selectOption("accept_edits");
    await until(storedMode, (m) => m === "accept_edits", "assistant.mode setting accept_edits");
    await sendPrompt(page, "hello");
    await entries(page, "agent").filter({ hasText: /^Hello$/ }).waitFor({ timeout: 30_000 });
    await waitIdle(page);
    assert.equal(await coreMode(), "accept_edits", "agent started in Accept edits");
    const olderAuto = await holdRequest("**/settings/values/assistant.mode");
    try {
      await modeSelect.selectOption("auto");
      await olderAuto.arrived;
      await modeSelect.selectOption("manual");
      await until(coreMode, (m) => m === "manual", "core mode Manual while the older Auto is still held");
      assert.equal(await storedMode(), "manual");
      // The core applies Manual before it answers, so wait for the older Auto's own answer.
      const refusedOlder = page.waitForResponse((r) => isModeWrite(r) && r.request().postData() === JSON.stringify("auto"));
      olderAuto.release();
      assert.equal((await refusedOlder).status(), 409, "the older Auto is refused after the newer Manual");
    } finally {
      await unrouteAndWait(page, olderAuto.release);
    }
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(await coreMode(), "manual", "the older Auto did not come back");
    await expectManual("an older Auto delivered after Manual");
    await expectApprovalAsked("running-after-older-auto");
    await expectApprovalAsked("next-thread-after-older-auto");

    // 5) S3: the answer to a start arrives after newer state (the agent is ready, and Manual was chosen since).
    //    The older snapshot does not overwrite it: the dock keeps showing the ready agent in Manual.
    await modeSelect.selectOption("accept_edits");
    await until(storedMode, (m) => m === "accept_edits", "assistant.mode setting accept_edits before the held start");
    let releaseStart = () => {};
    const startGate = new Promise<void>((resolve) => { releaseStart = resolve; });
    const holdStart = async (route: Route) => {
      const answer = await fetchRoute(route);
      await startGate;
      await route.fulfill({ response: answer });
    };
    await page.route("**/assistant/start", holdStart);
    try {
      const startAnswered = page.waitForResponse((r) => r.url().endsWith("/assistant/start"));
      await page.getByTestId("assistant-new-thread").click();
      await until(async () => (await call(client.api.GET("/assistant"))).state, (st) => st === "ready", "agent ready while its start answer is held");
      assert.equal(await coreMode(), "accept_edits", "agent started in Accept edits");
      await modeSelect.selectOption("manual");
      await until(coreMode, (m) => m === "manual", "core mode Manual before the start answer arrives");
      await until(() => modeSelect.inputValue(), (v) => v === "manual", "dock shows Manual before the start answer arrives");
      releaseStart();
      await startAnswered;
    } finally {
      await unrouteAndWait(page, releaseStart);
    }
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(await modeSelect.inputValue(), "manual", "the late start answer did not bring Accept edits back");
    await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 5_000 });
    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });

    // 6) B1 (round 5): Auto clicked while an earlier Accept edits is still unanswered waits for it. A Manual made
    //    meanwhile, here or by another client, cancels the queued Auto: it never goes out with the revision the
    //    Manual made, and the final mode is Manual.
    const sentAuto: string[] = [];
    const countAuto = (request: Request) => {
      if (request.url().endsWith("/settings/values/assistant.mode") && request.method() === "PUT" && request.postData() === JSON.stringify("auto")) sentAuto.push(request.url());
    };
    page.on("request", countAuto);
    for (const manualBy of ["this dock", "another client"]) {
      let releaseAnswer = () => {};
      const answerGate = new Promise<void>((resolve) => { releaseAnswer = resolve; });
      let reached = () => {};
      const accepted = new Promise<void>((resolve) => { reached = resolve; });
      let held = false;
      const holdAnswer = async (route: Route) => {
        if (held || route.request().method() !== "PUT") return route.fallback();
        held = true;
        const answer = await fetchRoute(route); // the core has taken Accept edits
        reached();
        await answerGate;
        await route.fulfill({ response: answer });
      };
      await page.route("**/settings/values/assistant.mode", holdAnswer);
      try {
        const answered = page.waitForResponse((r) => isModeWrite(r) && r.request().postData() === JSON.stringify("accept_edits"));
        await modeSelect.selectOption("accept_edits");
        await accepted;
        await modeSelect.selectOption("auto"); // queued behind the unanswered Accept edits
        if (manualBy === "this dock") {
          await modeSelect.selectOption("manual");
        } else {
          await call(client.api.PUT("/assistant/mode", { body: { mode: "manual" } })); // no session header: still applies
        }
        await until(coreMode, (m) => m === "manual", `core mode Manual (${manualBy}) while the queued Auto waits`);
        await new Promise((r) => setTimeout(r, 500)); // the core's events reach the dock
        releaseAnswer();
        await answered;
      } finally {
        await unrouteAndWait(page, releaseAnswer);
      }
      await new Promise((r) => setTimeout(r, 800));
      assert.deepEqual(sentAuto, [], `the queued Auto was not sent after a Manual by ${manualBy}`);
      assert.equal(await coreMode(), "manual", `core mode stays Manual after a Manual by ${manualBy}`);
      await expectManual(`a queued Auto and a Manual by ${manualBy}`);
    }

    // 7) Round 6 B1: the core builds Accept edits' answer only after another client's Manual committed, so the
    //    answer's revision and values already show the Manual; only its receipt names Accept edits' own revision.
    //    (Emulated: the answer is rebuilt from the settings read after the Manual, keeping the core's receipt.)
    //    The queued Auto continues only from the receipt, sees the later revision, and is not sent.
    {
      let releaseAnswer = () => {};
      const answerGate = new Promise<void>((resolve) => { releaseAnswer = resolve; });
      let reached = () => {};
      const accepted = new Promise<void>((resolve) => { reached = resolve; });
      let held = false;
      const lateAnswer = async (route: Route) => {
        if (held || route.request().method() !== "PUT") return route.fallback();
        held = true;
        const answer = await fetchRoute(route);
        reached();
        await answerGate;
        const own = (await answer.json()) as Record<string, unknown>;
        const now = await call(client.api.GET("/settings"));
        const body = { ...own, values: now.values, assistantModeRevision: now.assistantModeRevision };
        await route.fulfill({ response: answer, body: JSON.stringify(body) });
      };
      await page.route("**/settings/values/assistant.mode", lateAnswer);
      try {
        const answered = page.waitForResponse((r) => isModeWrite(r) && r.request().postData() === JSON.stringify("accept_edits"));
        await modeSelect.selectOption("accept_edits");
        await accepted;
        await modeSelect.selectOption("auto"); // queued behind the unanswered Accept edits
        await call(client.api.PUT("/assistant/mode", { body: { mode: "manual" } })); // another client
        await until(coreMode, (m) => m === "manual", "core mode Manual before Accept edits' late answer");
        releaseAnswer();
        await answered;
      } finally {
        await unrouteAndWait(page, releaseAnswer);
      }
      await new Promise((r) => setTimeout(r, 800));
      assert.deepEqual(sentAuto, [], "the queued Auto was not sent after an answer built past another client's Manual");
      assert.equal(await coreMode(), "manual", "core mode stays Manual after the late answer");
      await expectManual("an answer built after another client's Manual");
    }
    page.off("request", countAuto);

    // The tests after this one expect project A open.
    await stubOpenDialog(app, [projectA]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-indicator").click();
    await page.getByTestId("assistant-dock").waitFor({ state: "detached" });
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 3. Core crash with saved project open
  test("core crash while a saved project is open reopens the same project even with reopenLast off", async () => {
    const { app, page } = shell;
    // Turn off reopenLast so a plain --untitled restart would open Untitled instead of projectA.
    await call(client.api.PUT("/settings/values/{key}", { params: { path: { key: "project.reopenLast" } }, body: false as never }));
    assert.equal((await call(client.api.GET("/project"))).folder, projectA);

    const beforePid = await corePid(app);
    const beforeToken = client.endpoint.token;
    assert.ok(beforePid, "core pid must be known");

    process.kill(beforePid, "SIGKILL");
    await until(async () => !isAlive(beforePid), (dead) => dead, "crashed core to exit", 15_000);
    await until(
      async () => {
        const ep = await readEndpoint(page);
        return ep !== null && ep.token !== beforeToken;
      },
      Boolean,
      "restarted core with a new token",
      30_000,
    );
    client = await readyClient(page);

    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    const view = await call(client.api.GET("/project"));
    assert.equal(view.folder, projectA, "same saved project reopened after core crash");
    assert.equal(view.untitled, false);
    assert.equal(view.project.cuts.length, 2);
    await until(windowTitle, (t) => t === "project-a — KomaDirector", "window title to keep project-a");
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 4. Project switch with running job
  test("New and Open prompt while a job is running; Go back keeps it, Cancel jobs and continue switches", async () => {
    const { app, page } = shell;
    await page.getByTestId("workspace-arrange").click();
    await settleJobs(client);

    const startSlowJob = async () => {
      const [a, b] = (await call(client.api.GET("/project"))).project.cuts;
      assert.ok(a && b);
      const job = await call(client.api.POST("/jobs", {
        body: {
          pluginId: "generate.fake-blend",
          input: { cut_a: a.src, cut_b: b.src, count: 4 },
          settings: { step_delay_sec: 5 },
          useCache: false,
        },
      }));
      await page.getByTestId("jobs-indicator").click();
      await page.locator(`[data-testid=job][data-job-id="${job.id}"][data-state="running"]`).waitFor({ timeout: 15_000 });
      await page.getByTestId("jobs-indicator").click();
      await until(async () => hasPrivateOutput(job.id), Boolean, "the running job to create its private folder");
      return job.id;
    };
    const jobState = async (id: string) => (await call(client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }))).state;
    // A job cancelled by a switch ends after its opening was retired: its private output under the
    // config folder is removed and no run record reaches the old folder.
    const jobDiscarded = async (folder: string, id: string, what: string) => {
      await until(async () => hasPrivateOutput(id), (exists) => !exists, what);
      assert.equal((await client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } })).response.status, 404);
      assert.equal(existsSync(path.join(folder, "runs", id)), false, `${what}: no published output`);
      assert.equal(await recordedState(folder, id), null, `${what}: no run record after the switch`);
    };

    // 1) New while a job is running.
    const jobForNew = await startSlowJob();
    await page.getByRole("button", { name: "New…", exact: true }).click();
    const prompt = page.getByTestId("switch-with-jobs");
    await prompt.filter({ hasText: "1 job is still queued or running" }).waitFor();
    await prompt.getByRole("button", { name: "Go back" }).click();
    await prompt.waitFor({ state: "detached" });
    assert.equal((await call(client.api.GET("/project"))).folder, projectA);
    assert.equal(await jobState(jobForNew), "running");

    await page.getByRole("button", { name: "New…", exact: true }).click();
    await projectSwitch(page, "untitled", () => prompt.getByRole("button", { name: "Cancel jobs and continue" }).click());
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    await jobDiscarded(projectA, jobForNew, "job cancelled on New");

    // 2) Open while a job is running (switch back to projectA first, then open projectB).
    await stubOpenDialog(app, [projectA]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await settleJobs(client);

    const jobForOpen = await startSlowJob();
    await stubOpenDialog(app, [projectB]);
    await page.getByRole("button", { name: "Open…", exact: true }).click();
    await prompt.filter({ hasText: "1 job is still queued or running" }).waitFor();
    await prompt.getByRole("button", { name: "Go back" }).click();
    await prompt.waitFor({ state: "detached" });
    assert.equal((await call(client.api.GET("/project"))).folder, projectA);
    assert.equal(await jobState(jobForOpen), "running");

    await page.getByRole("button", { name: "Open…", exact: true }).click();
    await projectSwitch(page, "open", () => prompt.getByRole("button", { name: "Cancel jobs and continue" }).click());
    await page.getByTestId("project-name").filter({ hasText: /^project-b$/ }).waitFor({ timeout: 15_000 });
    await jobDiscarded(projectA, jobForOpen, "job cancelled on Open");
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 5. Leaving Timeline during export
  test("leaving Timeline during and after a render keeps progress and the finished video", async () => {
    const { page } = shell;
    await page.getByTestId("workspace-timeline").click();
    const panel = page.getByTestId("timeline-export");
    await panel.waitFor();
    await page.getByRole("list", { name: "Main track" }).getByRole("listitem").nth(1).waitFor({ timeout: 15_000 });

    await panel.getByTestId("export-plugin").locator('option[value="render.fake-gif"]').waitFor({ state: "attached", timeout: 15_000 });
    await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
    const sizes = await panel.getByTestId("export-size").locator("option").allTextContents();
    await panel.getByTestId("export-size").selectOption({ label: sizes.at(-1)! });

    // Pause the queue so the render stays in progress while we switch workspaces.
    await call(client.api.POST("/jobs/pause"));
    try {
      await panel.getByTestId("export-render").click();
      await panel.locator('[data-testid=export-job][data-state="queued"]').waitFor({ timeout: 15_000 });
      assert.equal(await panel.getByTestId("export-render").isDisabled(), true);
      await panel.getByRole("button", { name: "Cancel", exact: true }).waitFor();

      // Leave Timeline while the render is in progress, then come back.
      await page.getByTestId("workspace-arrange").click();
      await panel.waitFor({ state: "detached" });
      await page.getByTestId("workspace-timeline").click();
      await panel.waitFor();
      await panel.locator('[data-testid=export-job][data-state="queued"]').waitFor();
      await panel.getByRole("button", { name: "Cancel", exact: true }).waitFor();
    } finally {
      await call(client.api.POST("/jobs/resume"));
    }

    // Wait for completion, then leave Timeline again and verify the result remains.
    const output = panel.getByTestId("export-output");
    await output.waitFor({ timeout: 30_000 });
    const rel = await output.innerText();
    assert.match(rel, /^runs\/.+\/video\.gif$/);
    assert.equal(await panel.getByTestId("export-job").getAttribute("data-state"), "succeeded");

    await page.getByTestId("workspace-fill").click();
    await panel.waitFor({ state: "detached" });
    await page.getByTestId("workspace-timeline").click();
    await panel.waitFor();
    assert.equal(await panel.getByTestId("export-output").innerText(), rel);
    assert.equal(await panel.getByTestId("export-job").getAttribute("data-state"), "succeeded");
    await panel.getByRole("button", { name: "Save video as…" }).waitFor();
    await panel.getByRole("button", { name: "Show in folder" }).waitFor();
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 6. Keyless plugin
  test("in-process plugin missing its API key shows unavailable with Settings > Connections link and recovers when key is set", async () => {
    const { app, page } = shell;
    const dummyKey = "test-dummy-gemini-key-293";

    await page.getByTestId("workspace-fill").click();
    await page.getByTestId("fill-workspace").waitFor();
    await page.getByTestId("generate-plugin-select").selectOption("generate.gemini");

    const reason = page.getByTestId("plugin-unavailable");
    await reason.waitFor({ timeout: 15_000 });
    assert.match(await reason.innerText(), /GEMINI_API_KEY/);
    assert.equal(await page.getByTestId("generate-btn").isDisabled(), true, "Generate stays off without the key");
    assert.equal(await page.getByTestId("preview-btn").isDisabled(), true, "Preview stays off without the key");

    // Follow the Settings > Connections link and store a key through Electron's secret store (no network call).
    await reason.getByTestId("open-connections").click();
    await page.getByTestId("settings-section-connections").waitFor({ state: "visible" });
    await page.getByTestId("secret-GEMINI_API_KEY-input").fill(dummyKey);
    await page.getByTestId("connections-save").click();
    await page.getByTestId("secret-GEMINI_API_KEY-masked").waitFor({ timeout: 15_000 });
    await page.getByTestId("settings-dialog").getByRole("button", { name: "Done" }).click();
    await page.getByTestId("settings-dialog").waitFor({ state: "hidden" });

    await until(() => page.getByTestId("generate-btn").isEnabled(), Boolean, "Generate to enable once key is set", 15_000);
    await reason.waitFor({ state: "detached" });

    // Removing the key makes the plugin unavailable again.
    await page.getByTestId("settings-button").click();
    await page.getByTestId("settings-nav-connections").click();
    await page.getByTestId("secret-GEMINI_API_KEY-remove").click();
    await page.getByTestId("secret-GEMINI_API_KEY-input").waitFor({ timeout: 15_000 });
    await page.getByTestId("settings-dialog").getByRole("button", { name: "Done" }).click();
    await page.getByTestId("settings-dialog").waitFor({ state: "hidden" });

    await until(() => page.getByTestId("generate-btn").isDisabled(), Boolean, "Generate to disable once key is removed", 15_000);
    await reason.waitFor();
    assert.deepEqual(await cspViolations(app), []);
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 7. Fill child gaps
  test("Fill lists and edits nested child and grandchild gaps created by Make key across reopen", async () => {
    const { app, page } = shell;
    const gapRow = (afterId: string, beforeId: string) =>
      page.locator(`[data-testid="gap-row"][data-gap-key="${afterId}->${beforeId}"]`);
    const gapTreeRows = () =>
      page.getByTestId("gap-row").evaluateAll((els) =>
        els.map((el) => [el.getAttribute("data-gap-key") ?? "", el.getAttribute("data-gap-depth") ?? ""]),
      );
    const generateAndAccept = async (seed: string): Promise<string> => {
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      if (await page.getByTestId("fill-advanced-settings").isHidden()) {
        await page.getByTestId("fill-advanced-toggle").click();
      }
      await page.getByTestId("generate-count").fill("2");
      await page.getByTestId("generate-seed").fill(seed);
      await page.getByTestId("fill-advanced-toggle").click();
      await page.getByTestId("generate-btn").click();
      const first = page.getByTestId("candidate-item").first();
      await first.waitFor({ timeout: 20_000 });
      const chosenPath = await first.getAttribute("data-path");
      assert.ok(chosenPath, "candidate must have a path");
      await page.getByTestId("candidate-accept").click();
      await page.locator(`[data-testid="chosen-item"][data-path="${chosenPath}"]`).waitFor({ timeout: 10_000 });
      return chosenPath;
    };

    const { folder, project } = await call(client.api.GET("/project"));
    const [c1, c2] = project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);

    await page.getByTestId("workspace-fill").click();
    await page.getByTestId("fill-workspace").waitFor();
    await gapRow(c1, c2).getByTestId("gap-select").click();

    // Generate, accept, and Make key on the root gap.
    await generateAndAccept("501");
    await page.getByLabel("Key frame").fill("15");
    await page.getByRole("button", { name: "Make key" }).click();
    await page.locator('[data-testid="key-marker"][data-key="k0001"]').waitFor({ timeout: 10_000 });

    await gapRow(c1, "k0001").waitFor();
    await gapRow("k0001", c2).waitFor();
    assert.deepEqual(await gapTreeRows(), [
      [`${c1}->${c2}`, "0"],
      [`${c1}->k0001`, "1"],
      [`k0001->${c2}`, "1"],
    ]);

    // Edit left child gap, generate and accept, then make a nested key.
    await gapRow(c1, "k0001").getByTestId("gap-select").click();
    await page.getByTestId("staging-empty").waitFor();
    const leftChosen = await generateAndAccept("502");
    await gapRow(c1, "k0001").getByTestId("gap-status").filter({ hasText: "✓1" }).waitFor();

    // Edit right child gap, generate and accept.
    await gapRow("k0001", c2).getByTestId("gap-select").click();
    await page.getByTestId("staging-empty").waitFor();
    const rightChosen = await generateAndAccept("503");
    await gapRow("k0001", c2).getByTestId("gap-status").filter({ hasText: "✓1" }).waitFor();

    // Nested key in left child gap produces two grandchild gaps.
    await gapRow(c1, "k0001").getByTestId("gap-select").click();
    await page.locator(`[data-testid="chosen-item"][data-path="${leftChosen}"]`).waitFor();
    await page.getByLabel("Key frame").fill("6");
    await page.getByRole("button", { name: "Make key" }).click();
    await page.locator('[data-testid="key-marker"][data-key="k0002"]').waitFor({ timeout: 10_000 });

    await gapRow(c1, "k0002").waitFor();
    await gapRow("k0002", "k0001").waitFor();
    assert.deepEqual(await gapTreeRows(), [
      [`${c1}->${c2}`, "0"],
      [`${c1}->k0001`, "1"],
      [`${c1}->k0002`, "2"],
      ["k0002->k0001", "2"],
      [`k0001->${c2}`, "1"],
    ]);

    // Select a grandchild gap (both endpoints are keys), generate and accept.
    await gapRow("k0002", "k0001").getByTestId("gap-select").click();
    await page.getByTestId("staging-empty").waitFor();
    const grandChosen = await generateAndAccept("504");
    await gapRow("k0002", "k0001").getByTestId("gap-status").filter({ hasText: "✓1" }).waitFor();
    await settleJobs(client);

    // Wait for ui.projectViews to remember the active grandchild gap, then close and reopen the project.
    await until(
      async () => {
        const views = (await call(client.api.GET("/settings"))).values["ui.projectViews"] as Record<string, { gap?: [string, string] | null }> | undefined;
        return JSON.stringify(views?.[folder]?.gap ?? null);
      },
      (v) => v === JSON.stringify(["k0002", "k0001"]),
      "grandchild gap selection to be remembered",
    );
    await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    await stubOpenDialog(app, [folder]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await page.getByTestId("fill-workspace").waitFor({ timeout: 15_000 });

    await gapRow("k0002", "k0001").and(page.locator('[data-active="true"]')).waitFor({ timeout: 15_000 });
    assert.deepEqual(await gapTreeRows(), [
      [`${c1}->${c2}`, "0"],
      [`${c1}->k0001`, "1"],
      [`${c1}->k0002`, "2"],
      ["k0002->k0001", "2"],
      [`k0001->${c2}`, "1"],
    ]);
    await page.locator(`[data-testid="chosen-item"][data-path="${grandChosen}"]`).waitFor();
    await gapRow("k0001", c2).getByTestId("gap-select").click();
    await page.locator(`[data-testid="chosen-item"][data-path="${rightChosen}"]`).waitFor();
    assert.deepEqual(await cspViolations(app), []);
    assert.equal(await hasFocus(), false);
  });

  // ---------------------------------------------------------------- 8. Jobs belong to one project
  test("after New, the previous project's failed and winding-down jobs are not listed and do not block Save as or a switch", async () => {
    const { app, page } = shell;
    await settleJobs(client);
    if ((await call(client.api.GET("/project"))).untitled) {
      // Run on its own: start from a saved project with two cuts, as the earlier tests leave it.
      await importTwoCuts("cuts-308-old");
      await stubSaveDialog(app, path.join(work, "project-g"));
      await page.getByTestId("save-as").click();
      await page.getByTestId("project-name").filter({ hasText: /^project-g$/ }).waitFor({ timeout: 15_000 });
    }
    const { project, folder: oldFolder } = await call(client.api.GET("/project"));
    const [a, b] = project.cuts;
    assert.ok(a && b);
    const submit = (settings: Record<string, unknown>) =>
      call(client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a.src, cut_b: b.src, count: 1 }, settings, gap: [a.id, b.id], useCache: false },
      }));
    const jobState = async (id: string) => call(client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }));

    // A failed job, and one that keeps running for a while after it is cancelled.
    const failed = await submit({ fail: "boom" });
    await until(async () => (await jobState(failed.id)).state, (s) => s === "failed", "the old job to fail");
    const slow = await submit({ step_delay_sec: 10, cancel_delay_sec: 25 });
    try {
      await until(async () => (await jobState(slow.id)).state, (s) => s === "running", "the slow job to run");
      await until(async () => hasPrivateOutput(slow.id), Boolean, "the slow job to create its private folder");
      await page.getByTestId("jobs-failed").waitFor({ timeout: 15_000 });

      await page.getByRole("button", { name: "New…", exact: true }).click();
      await projectSwitch(page, "untitled", () => page.getByTestId("switch-with-jobs").getByRole("button", { name: "Cancel jobs and continue" }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      // The old opening's job is hidden while its worker still holds its private folder.
      assert.equal((await client.api.GET("/jobs/{job_id}", { params: { path: { job_id: slow.id } } })).response.status, 404);
      assert.ok(hasPrivateOutput(slow.id), "the cancelled job is still winding down");

      // The new project lists none of the old jobs: not in the indicator, the drawer or the API.
      assert.deepEqual((await call(client.api.GET("/jobs"))).jobs, []);
      assert.equal(await page.getByTestId("jobs-failed").count(), 0);
      assert.equal(await page.getByTestId("jobs-running").count(), 0);
      await page.getByTestId("jobs-indicator").click();
      await page.getByTestId("jobs-empty").waitFor();
      assert.equal(await page.getByTestId("job").count(), 0);
      await page.getByTestId("jobs-indicator").click();

      // Its cuts get the same default ids, so the old jobs' gap tag would match its gap in the Fill strip.
      const ids = await importTwoCuts("cuts-308");
      assert.deepEqual(ids, [a.id, b.id], "default cut ids collide with the previous project's");
      await page.getByTestId("workspace-fill").click();
      const status = page.locator(`[data-testid="gap-row"][data-gap-key="${a.id}->${b.id}"]`).getByTestId("gap-status");
      await status.waitFor({ timeout: 15_000 });
      // An empty job list before Fill submits its classifier is not completion.
      await page.getByTestId("gap-class-by").filter({ hasText: "computed · prompt." }).waitFor({ timeout: 20_000 });
      await settleJobs(client);
      await status.filter({ hasText: /^empty$/ }).waitFor({ timeout: 5_000 });

      // Save as is not refused because of the old project's job, and a switch does not ask about it.
      await stubSaveDialog(app, path.join(work, "project-h"));
      const current = await call(client.api.GET("/project"));
      assert.ok(current.project.gaps[0]?.gapClass);
      const [response] = await Promise.all([
        page.waitForResponse((r) => r.request().method() === "POST" && new URL(r.url()).pathname === "/project/save-as"),
        page.getByTestId("save-as").click(),
      ]);
      assert.equal(response.request().headers()["x-project-opening"], current.opening);
      assert.equal(response.status(), 200, "the previous opening's worker must not block Save as");
      assert.equal((await call(client.api.GET("/project"))).opening, current.opening);
      await page.getByTestId("project-name").filter({ hasText: /^project-h$/ }).waitFor({ timeout: 15_000 });
      assert.ok(hasPrivateOutput(slow.id), "Save as did not wait for the old job");
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      assert.equal(await page.getByTestId("switch-with-jobs").count(), 0);
      assert.ok(hasPrivateOutput(slow.id), "the switch did not wait for the old job");
    } finally {
      // Let the old job end before teardown: quitting asks while a job still runs. Its cancel was
      // requested by New (or is asked for here while its opening is still open).
      const stillOpen = (await call(client.api.GET("/project"))).folder === oldFolder;
      if (stillOpen) {
        await call(client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: slow.id } } }));
      }
      // A job runs in private storage under the config folder; it is removed once the job ended
      // (docs/design/project-opening-queue.md).
      await until(async () => hasPrivateOutput(slow.id), (exists) => !exists, "the old job to end", 60_000);
      if (stillOpen) {
        await until(() => recordedState(oldFolder, slow.id), (s) => s === "cancelled", "the old job's record", 15_000);
      }
    }
    // Its opening was retired before it ended: nothing reaches the old folder.
    assert.equal(await recordedState(oldFolder, slow.id), null, "a job ending after its opening was retired is discarded");
    assert.deepEqual((await call(client.api.GET("/jobs"))).jobs, []);
    assert.equal(await page.getByTestId("job").count(), 0);
    assert.equal(await hasFocus(), false);
  });
});
