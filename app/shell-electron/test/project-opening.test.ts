// One opening for the open project, end to end (docs/design/project-opening.md): the shell,
// the UI and the core follow the core's opening instead of tracking the open project each on its own.
// Each test reproduces one issue the old split caused and a late Auto
// lowering; the old behaviour is named in each test. Real Electron shell, compiled UI and real Python
// core, with fake plugins and the scripted ACP test agent. The window stays off screen and never steals
// focus (KOMADIRECTOR_TEST=1, test/launch.ts).
import { type CoreClient, call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { cp, mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { ElectronApplication, Locator, Page, Request, Route } from "playwright-core";
import { followingClient, openingHeader } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import { developmentCore } from "../src/core.ts";
import { hold, isAlive, stubOpenDialog, stubSaveDialog, until, writeImages } from "./app-driver.ts";
import { corePid, type Launched, launch } from "./launch.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

/**
 * Core hooks for the test, loaded by Python at startup (`sitecustomize`): a Save as copy (`save`) and an
 * authorized gap prompt change before its admission (`change`, on its request thread, after the agent's
 * token and grant were checked) wait while the test holds them. Armed per use (`<name>.armed`), so other
 * runs are not held. A held change writes how it ended to `change.done` (an error type, or `applied`).
 */
const SITECUSTOMIZE = `
import os
import time
from pathlib import Path

_dir = os.environ.get("KOMADIRECTOR_TEST_HOOKS")

if _dir:
    _hooks = Path(_dir)

    def _hold(name):
        armed = _hooks / f"{name}.armed"
        if not armed.exists():
            return False
        armed.unlink()
        (_hooks / f"{name}.paused").write_text("paused", encoding="utf-8")
        release = _hooks / f"{name}.release"
        deadline = time.monotonic() + 60.0
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        release.unlink(missing_ok=True)
        return True

    from komadirector.project import untitled as _untitled

    _real_move = _untitled.move_or_copy

    def _held_move_or_copy(*args, **kwargs):
        _hold("save")
        return _real_move(*args, **kwargs)

    _untitled.move_or_copy = _held_move_or_copy

    from komadirector.api.state import CoreState as _CoreState

    _real_run = _CoreState.run

    def _held_run(self, name, fn, **kwargs):
        held = name == "gaps.set_gap_prompt" and _hold("change")
        try:
            return _real_run(self, name, fn, **kwargs)
        except Exception as e:
            if held:
                (_hooks / "change.done").write_text(type(e).__name__, encoding="utf-8")
                held = False
            raise
        finally:
            if held:
                (_hooks / "change.done").write_text("applied", encoding="utf-8")

    _CoreState.run = _held_run

    from komadirector.project.errors import ProjectWriteError as _WriteError

    _real_operation_run = _CoreState.run

    def _failing_run(self, name, fn, **kwargs):
        failing = _hooks / "closefail.armed"
        if name == "project.close" and failing.exists():
            failing.unlink()
            raise _WriteError("the test made this Close fail")
        return _real_operation_run(self, name, fn, **kwargs)

    _CoreState.run = _failing_run
`.trimStart();

interface Box {
  message: string;
  buttons?: string[] | undefined;
}

async function readEndpoint(page: Page): Promise<{ baseUrl: string; token: string } | null> {
  return page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint?: { baseUrl: string; token: string } | null } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint ?? null;
  });
}

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

async function sendPrompt(page: Page, text: string): Promise<void> {
  await page.getByTestId("assistant-input").fill(text);
  await page.getByTestId("assistant-input").press("Enter");
}

/**
 * Starts a thread with the scripted test agent. The dock otherwise picks the first ready agent, which is a
 * real one (such as agy) on a machine that has it installed.
 */
async function newFakeThread(page: Page): Promise<void> {
  await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
  await page.getByTestId("assistant-new-thread").click();
  await page.getByTestId("assistant-agent").filter({ hasText: "Fake agent" }).waitFor({ timeout: 30_000 });
}

async function waitIdle(page: Page): Promise<void> {
  await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 60_000 });
}

/** Answers native message boxes: the first `held` ones wait for `answer(i, response)`, the rest are answered 0. */
async function holdBoxes(app: ElectronApplication): Promise<void> {
  await app.evaluate(({ dialog }) => {
    const g = globalThis as unknown as { __boxes: Box[]; __answers: ((n: number) => void)[]; __realBox?: typeof dialog.showMessageBox };
    g.__realBox ??= dialog.showMessageBox;
    g.__boxes = [];
    g.__answers = [];
    dialog.showMessageBox = ((...args: unknown[]) => {
      const options = (args.length > 1 ? args[1] : args[0]) as Box;
      g.__boxes.push({ message: options.message, buttons: options.buttons });
      return new Promise((resolve) => g.__answers.push((response) => resolve({ response, checkboxChecked: false })));
    }) as typeof dialog.showMessageBox;
  });
}

const boxes = (app: ElectronApplication): Promise<Box[]> =>
  app.evaluate(() => (globalThis as unknown as { __boxes: Box[] }).__boxes);

async function answerBox(app: ElectronApplication, index: number, response: number): Promise<void> {
  await until(() => boxes(app), (shown) => shown.length > index, `message box ${index}`);
  await app.evaluate((_electron, [i, r]) => {
    (globalThis as unknown as { __answers: ((n: number) => void)[] }).__answers[i]!(r);
  }, [index, response] as const);
}

describe("one opening for the open project", () => {
  let shell: Launched;
  let client: CoreClient;
  let work: string;
  let hooks: string;
  let projectA: string;

  const opening = async () => (await call(client.api.GET("/project"))).opening;
  const gapRow = (page: Page, c1: string, c2: string) =>
    page.locator(`[data-testid="gap-row"][data-gap-key="${c1}->${c2}"]`).getByTestId("gap-select");

  async function importTwoCuts(dirName: string): Promise<[string, string]> {
    const { app, page } = shell;
    const files = await writeImages(path.join(work, dirName), 2, dirName);
    await stubOpenDialog(app, files);
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });
    const [c1, c2] = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);
    return [c1, c2];
  }

  /**
   * Waits until the core has no queued or running job. Fill classifies a new gap with a job of its own
   * (`prompt.template`), and the core refuses Save as (409) while any job runs: a test that saves right
   * after Fill would race it, and on a slow runner lose.
   */
  async function jobsSettled(): Promise<void> {
    await until(
      async () => (await call(client.api.GET("/jobs"))).jobs.filter((j) => j.state === "queued" || j.state === "running").length,
      (busy) => busy === 0,
      "no queued or running job",
      30_000,
    );
  }

  async function arm(name: string): Promise<{ paused: () => Promise<void>; release: () => Promise<void> }> {
    await writeFile(path.join(hooks, `${name}.armed`), "armed", "utf-8");
    return {
      paused: () => until(async () => existsSync(path.join(hooks, `${name}.paused`)), (seen) => seen, `${name} to pause`).then(() => undefined),
      release: async () => {
        await rm(path.join(hooks, `${name}.paused`), { force: true });
        await writeFile(path.join(hooks, `${name}.release`), "go", "utf-8");
      },
    };
  }

  before(async () => {
    // realpath resolves Windows 8.3 short paths and macOS /var -> /private/var to match the core's paths.
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-opening-")));
    hooks = path.join(work, "hooks");
    await mkdir(hooks);
    await writeFile(path.join(hooks, "sitecustomize.py"), SITECUSTOMIZE, "utf-8");
    projectA = path.join(work, "project-a");
    const existing = process.env.PYTHONPATH;
    shell = await launch({
      KOMADIRECTOR_CONFIG_DIR: path.join(work, "config"),
      KOMADIRECTOR_TEST_HOOKS: hooks,
      PYTHONPATH: existing ? `${hooks}${path.delimiter}${existing}` : hooks,
    });
    // The page's beforeunload reaches Playwright as a dialog, but Electron answers it with the shell's
    // prompt (will-prevent-unload) and shows none: with a listener Playwright leaves it alone.
    shell.page.on("dialog", () => undefined);
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 60_000 });
    await shell.page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    const endpoint = await readEndpoint(shell.page);
    assert.ok(endpoint, "core endpoint must be ready");
    client = followingClient(endpoint);
    await call(client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
  });

  after(async () => {
    if (client) await call(client.api.POST("/assistant/stop")).catch(() => undefined);
    const pid = shell ? await corePid(shell.app).catch(() => null) : null;
    if (shell) await shell.close();
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    if (pid !== null) await until(async () => !isAlive(pid), (dead) => dead, `core pid ${pid} to exit`, 10_000);
  });

  test("stars and the negative prompt stay when Save as's event and refetch beat its answer", async () => {
    const { app, page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 30_000 });
    const [c1, c2] = await importTwoCuts("cuts-332");
    await page.getByTestId("workspace-fill").click();
    await gapRow(page, c1, c2).click();
    await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
    if (await page.getByTestId("fill-advanced-settings").isHidden()) await page.getByTestId("fill-advanced-toggle").click();
    await page.getByTestId("generate-count").fill("2");
    await page.getByTestId("generate-btn").click();
    const items = page.getByTestId("candidate-item");
    await items.nth(1).waitFor({ timeout: 30_000 });
    await items.nth(1).click();
    await page.getByTestId("candidate-keep").click();
    await page.getByTestId("candidate-keep").and(page.locator("[aria-pressed=true]")).waitFor();
    await page.getByTestId("gap-negative-prompt").fill("blurry");
    const before = await opening();

    // The core saves and announces the new folder; its answer to the UI is held, so the event and the
    // refetch it prompts show the saved project first. Before: the Workbench reset on the folder change,
    // ahead of the Save as marker the answer set, and the star and the negative prompt were lost.
    await jobsSettled();
    const answer = await hold(page, "**/project/save-as", "POST", "response");
    await stubSaveDialog(app, projectA);
    await page.getByRole("button", { name: "Save as…" }).click();
    await answer.arrived;
    try {
      await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 30_000 });
      assert.equal(await opening(), before, "Save as keeps the opening");
      await items.nth(1).click();
      assert.equal(await page.getByTestId("candidate-keep").getAttribute("aria-pressed"), "true", "the star stays before the answer");
      assert.equal(await page.getByTestId("gap-negative-prompt").inputValue(), "blurry", "the negative prompt stays before the answer");
    } finally {
      // A held answer would leave Save as in progress for every later test.
      answer.release();
    }
    await page.getByTestId("save-as-progress").waitFor({ state: "hidden", timeout: 15_000 });
    assert.equal(await page.getByTestId("candidate-keep").getAttribute("aria-pressed"), "true", "and after it");
    assert.equal(await page.getByTestId("gap-negative-prompt").inputValue(), "blurry");
  });

  test("opening the same folder again starts a new opening with a fresh screen", async () => {
    const { app, page } = shell;
    const before = await opening();
    const [c1, c2] = (await call(client.api.GET("/project"))).project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);

    // Before: the Workbench and Fill were keyed by folder, so the same folder kept the last opening's
    // stars and selection. The negative prompt is in the project, so it is there again.
    await stubOpenDialog(app, [projectA]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await until(opening, (now) => now !== before, "a new opening of the same folder");
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor();
    await page.getByTestId("workspace-fill").click();
    await gapRow(page, c1, c2).click();
    await page.getByTestId("candidate-item").nth(1).click();
    assert.equal(await page.getByTestId("candidate-keep").getAttribute("aria-pressed"), "false", "the star belonged to the last opening");
    assert.equal(await page.getByTestId("gap-negative-prompt").inputValue(), "blurry", "the negative prompt was saved");
  });

  test("New shows none of the last project's assistant history, even before its list is read again", async () => {
    const { page } = shell;
    await page.getByTestId("assistant-indicator").click();
    await newFakeThread(page);
    await waitIdle(page);
    await sendPrompt(page, "hello");
    await entries(page, "agent").first().waitFor({ timeout: 60_000 });
    await waitIdle(page);
    const threadA = (await call(client.api.GET("/assistant"))).threadId;
    assert.ok(threadA);
    // A second thread makes A a past thread (the current one opens in the live view). New thread is
    // disabled while a thread runs or stops, so A is stopped first.
    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    await newFakeThread(page);
    await until(async () => (await call(client.api.GET("/assistant"))).threadId, (id) => id !== threadA, "a second thread");
    await waitIdle(page);
    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-history").click();
    await page.locator(`[data-testid=assistant-history-item][data-thread-id="${threadA}"]`).click();
    await page.getByTestId("assistant-past").waitFor();

    // The next reads of the history answer only when the test lets them, so a list the UI shows before
    // then can only come from its cache. Before: that cache was keyed by the core, not the opening, and New
    // (`project.untitled`) did not even invalidate it: A's thread was listed in the new project.
    let releaseReads = () => {};
    const reads = new Promise<void>((resolve) => { releaseReads = resolve; });
    const holdReads = async (route: Route) => {
      if (route.request().method() !== "GET") return route.fallback();
      await reads;
      await route.continue();
    };
    await page.route("**/assistant/threads**", holdReads);
    try {
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      await page.getByTestId("assistant-past").waitFor({ state: "hidden", timeout: 5_000 });
      await page.getByTestId("assistant-history").click();
      await page.getByTestId("assistant-history-list").waitFor();
      assert.equal(await page.locator(`[data-testid=assistant-history-item][data-thread-id="${threadA}"]`).count(), 0, "A's thread is not listed in New");
    } finally {
      // Release first, then wait for held handlers before removing routes.
      await unrouteAndWait(page, releaseReads);
    }
    await page.getByTestId("assistant-history-list").filter({ hasText: "No past threads in this project yet." }).waitFor({ timeout: 15_000 });
    await page.getByTestId("assistant-history").click();
  });

  test("a New answered after another project opened acts on the project it was asked for, never the new one", async () => {
    const { page } = shell;
    await importTwoCuts("cuts-335-u2");
    const asked = await opening();

    // New on an untitled project with content asks first. While the question is open another client opens
    // an edited Untitled B. Before Don't save went out with the opening on screen when it was sent,
    // B's, and discarded B. The question is about A's snapshot: once B is shown it is
    // dismissed without sending anything.
    await page.getByRole("button", { name: "New…", exact: true }).click();
    const prompt = page.getByTestId("close-untitled");
    await prompt.waitFor();
    const created = await call(client.api.POST("/project/untitled", { headers: openingHeader(asked) }));
    const b = created.opening;
    const files = await writeImages(path.join(work, "cuts-335-b"), 2, "b");
    await call(client.api.POST("/cuts/import", { body: { files }, headers: openingHeader(b) }));
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });
    await until(async () => (await call(client.api.GET("/project"))).opening, (o) => o === b, "B to be open");

    const sent: string[] = [];
    const watch = (r: Request) => {
      if (r.method() === "POST" && new URL(r.url()).pathname === "/project/untitled") sent.push(r.headers()["x-project-opening"] ?? "");
    };
    page.on("request", watch);
    await prompt.getByRole("button", { name: "Don't save" }).click();
    await prompt.waitFor({ state: "hidden" });
    await new Promise((resolve) => setTimeout(resolve, 1_000));
    page.off("request", watch);
    assert.deepEqual(sent, [], "nothing went out for the project asked about, and nothing for B");
    assert.notEqual(asked, b);
    const now = await call(client.api.GET("/project"));
    assert.equal(now.opening, b, "B is still open");
    assert.ok(existsSync(created.folder), "B was not discarded");
    assert.equal(now.project.cuts.length, 2);
    await page.getByRole("alert").filter({ hasText: /changed|another/i }).first().waitFor({ timeout: 10_000 });
  });

  test("the close prompt's Don't save never discards a project opened while it was asking", async () => {
    const { app, page } = shell;
    const shown = await call(client.api.GET("/project"));
    assert.ok(shown.untitled && shown.hasContent);
    await holdBoxes(app);

    // Close the window: the UI blocks the unload and the shell asks Save as / Don't save / Cancel, for the
    // opening it announced. While the question is open, another client opens project A.
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });
    await until(() => boxes(app), (b) => b.length === 1, "the close question");
    await call(client.api.POST("/project/open", { body: { folder: projectA }, headers: openingHeader(shown.opening) }));
    await until(async () => (await call(client.api.GET("/project"))).folder, (f) => f === projectA, "A to be open");

    // Before: Don't save closed whatever was open (A) with no expected opening, and the window closed.
    await answerBox(app, 0, 1);
    await until(() => boxes(app), (b) => b.length === 2, "the refusal message");
    assert.equal((await boxes(app))[1]?.message, "The open project changed.");
    await answerBox(app, 1, 0);
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "the window stays open");
    assert.equal((await call(client.api.GET("/project"))).folder, projectA, "A stays open");
    assert.ok(existsSync(shown.folder), "the shelved untitled project is kept");
    await page.getByTestId("project-name").filter({ hasText: /^project-a$/ }).waitFor({ timeout: 15_000 });
    await app.evaluate(({ dialog }) => {
      // The tests that follow answer no box: `delete` would leave no function at all.
      const g = globalThis as unknown as { __realBox: typeof dialog.showMessageBox };
      dialog.showMessageBox = g.__realBox;
    });
  });

  test("a late Manual from the last project is refused (409) and the UI reads the mode again", async () => {
    const { page } = shell;
    const modeSelect = page.getByTestId("assistant-mode");
    // On a slow runner the dock can still show the last test's project for a moment: a choice made for it is
    // refused (409) and the dock reads the mode again, so the test chooses until the core has Auto.
    await until(
      async () => {
        await modeSelect.selectOption("auto");
        await new Promise((resolve) => setTimeout(resolve, 500));
        return (await call(client.api.GET("/settings"))).values["assistant.mode"];
      },
      (m) => m === "auto",
      "Auto in A",
      30_000,
    );
    const inA = await opening();

    // The Manual chosen in A reaches the core only after New: it names A and is refused.
    const lowering = await hold(page, "**/settings/values/assistant.mode", "PUT", "request");
    await modeSelect.selectOption("manual");
    await lowering.arrived;
    await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
    await until(opening, (now) => now !== inA, "New to open another project");
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    // Reads of the settings from the moment the late Manual is released: the observer is in place before
    // the refusal can answer, so the read it causes is never missed. Reads the New itself
    // caused went out before the release.
    const reads: Request[] = [];
    const watch = (r: Request) => {
      if (r.method() === "GET" && new URL(r.url()).pathname === "/settings") reads.push(r);
    };
    page.on("request", watch);
    const late = page.waitForResponse((r) => r.url().endsWith("/settings/values/assistant.mode") && r.request().method() === "PUT");
    lowering.release();
    const response = await late;
    assert.deepEqual([response.status(), response.request().headers()["x-project-opening"]], [409, inA]);
    await until(async () => reads.length, (n) => n > 0, "the UI to read the settings again", 10_000);
    page.off("request", watch);
    await until(() => modeSelect.inputValue(), (v) => v === "manual", "the dock to show the new project's Manual");
    assert.equal((await call(client.api.GET("/assistant"))).mode, "manual");
  });

  test("Allow during Save as keeps the card; the change applies when it is answered again", async () => {
    const { app, page } = shell;
    const [c1, c2] = await importTwoCuts("cuts-333");
    await newFakeThread(page);
    await waitIdle(page);
    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: c1, before: c2, text: "during-save-as" })}`);
    const allow = page.getByTestId("approval-allow");
    await allow.waitFor({ timeout: 30_000 });

    // Save as copies while the test holds the copy; Allow then answers busy. Before: the approval was spent
    // and the change refused, with nothing left to retry.
    await jobsSettled();
    const save = await arm("save");
    const target = path.join(work, "project-c");
    await stubSaveDialog(app, target);
    await page.getByRole("button", { name: "Save as…" }).click();
    await save.paused();
    await allow.click();
    await page.getByTestId("approval-refused").filter({ hasText: /being saved to a new folder/ }).waitFor({ timeout: 10_000 });
    assert.equal(await allow.isVisible(), true, "the card stays to answer again");
    await save.release();
    await page.getByTestId("project-name").filter({ hasText: /^project-c$/ }).waitFor({ timeout: 30_000 });

    const replies = await entries(page, "agent").count();
    await allow.click();
    await entries(page, "agent").nth(replies).waitFor({ timeout: 60_000 });
    await waitIdle(page);
    const gap = (await call(client.api.GET("/project"))).project.gaps.find((g) => g.after === c1 && g.before === c2);
    assert.equal(gap?.prompt.text, "during-save-as", "the change applied once answered after the copy");
    const saved = JSON.parse(await readFile(path.join(target, "project.json"), "utf-8")) as { gaps: { after: string; before: string; prompt: { text: string } }[] };
    assert.equal(saved.gaps.find((g) => g.after === c1 && g.before === c2)?.prompt.text, "during-save-as");
    // Stop answers 202 at once; the stopped status says when it ended.
    await call(client.api.POST("/assistant/stop"));
    await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 15_000 });
  });

  test("an approved change authorized before another project opened never changes the new one", async () => {
    const { app, page } = shell;
    const before = await call(client.api.GET("/project"));
    const [c1, c2] = before.project.cuts.map((c) => c.id);
    assert.ok(c1 && c2);
    // D is a copy of the open project C, so the change's gap exists in both.
    const copy = path.join(work, "project-d");
    await cp(before.folder, copy, { recursive: true });
    await newFakeThread(page);
    await waitIdle(page);
    await sendPrompt(page, `tool set_gap_prompt ${JSON.stringify({ after: c1, before: c2, text: "from-the-last-project" })}`);
    const allow = page.getByTestId("approval-allow");
    await allow.waitFor({ timeout: 30_000 });

    // Allow: the agent's change passes its token and grant check in C, then waits before the core
    // admits it while the user opens D. What it protects: the change keeps the opening it was authorized
    // in through admission, so it is refused (409) instead of written to D. It is a guard on the shipped
    // behaviour, not a red/green proof: the base of this PR already refuses it (the fix landed in
    //), so the test passes there too.
    const change = await arm("change");
    await allow.click();
    await change.paused();
    await stubOpenDialog(app, [copy]);
    await projectSwitch(page, "open", () => page.getByRole("button", { name: "Open…", exact: true }).click());
    await until(async () => (await call(client.api.GET("/project"))).folder, (f) => f === copy, "D to be open");
    await change.release();

    const prompt = async (folder: string) => {
      const saved = JSON.parse(await readFile(path.join(folder, "project.json"), "utf-8")) as { gaps: { after: string; before: string; prompt: { text: string } }[] };
      return saved.gaps.find((g) => g.after === c1 && g.before === c2)?.prompt.text;
    };
    const done = path.join(hooks, "change.done");
    await until(async () => existsSync(done), (seen) => seen, "the core to answer the change");
    assert.equal(await readFile(done, "utf-8"), "ProjectChangedError", "the change was refused for the opening it was authorized in");
    const shown = (await call(client.api.GET("/project"))).project.gaps.find((g) => g.after === c1 && g.before === c2);
    assert.equal(shown?.prompt.text, "during-save-as", "D is unchanged");
    assert.equal(await prompt(copy), "during-save-as", "and so is its file");
    assert.equal(await prompt(before.folder), "during-save-as", "C was closed before the change was admitted");
    await call(client.api.POST("/assistant/stop")).catch(() => undefined);
  });

  // ------------------------------------------------------------------ review: intent capture
  // Each test below fails on the head the review named (600488b): there the UI filled in the opening on
  // screen when a request went out, and the shell asked about the opening it had last heard of.

  /**
   * Opens a new untitled project as another client would, with `cuts` imported, and waits for the UI to show it.
   * With two or more, choose Arrange first: such a project keeps the workspace on screen.
   */
  async function otherClientUntitled(name: string, cuts: number): Promise<{ opening: string; folder: string }> {
    const created = await call(client.api.POST("/project/untitled", { headers: openingHeader(await opening()) }));
    if (cuts > 0) {
      const files = await writeImages(path.join(work, name), cuts, name);
      await call(client.api.POST("/cuts/import", { body: { files }, headers: openingHeader(created.opening) }));
    }
    const { page } = shell;
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
    if (cuts > 0) await page.getByTestId("cut-count").filter({ hasText: `${cuts} cut` }).waitFor({ timeout: 15_000 });
    return { opening: created.opening, folder: created.folder };
  }

  /** Requests from the page to the core's lifecycle routes, from now on. */
  function watchLifecycle(page: Page): { seen: string[]; stop: () => void } {
    const seen: string[] = [];
    const watch = (r: Request) => {
      const route = new URL(r.url()).pathname;
      if (r.method() === "POST" && route.startsWith("/project/")) seen.push(route);
    };
    page.on("request", watch);
    return { seen, stop: () => page.off("request", watch) };
  }

  test("H1: a Close of an empty Untitled keeps a first import that reached the core first, then asks", async () => {
    const { page } = shell;
    await page.getByTestId("workspace-arrange").click();
    const empty = await otherClientUntitled("h1-empty", 0);
    // The UI closes an empty untitled project without a question. The Close waits while another client's
    // first import lands. Before: the core discarded the project with the import in it (204).
    const close = await hold(page, "**/project/close", "POST", "request");
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await close.arrived;
    const files = await writeImages(path.join(work, "h1-late"), 2, "late");
    await call(client.api.POST("/cuts/import", { body: { files }, headers: openingHeader(empty.opening) }));
    const answered = page.waitForResponse((r) => new URL(r.url()).pathname === "/project/close");
    close.release();
    const response = await answered;
    assert.equal(response.status(), 409, "the core keeps the work the Close was not confirmed for");
    assert.ok(existsSync(empty.folder), "the untitled project with the late import is kept");
    assert.equal(await opening(), empty.opening, "and stays open");
    // The UI shows the work and asks about it now.
    const prompt = page.getByTestId("close-untitled");
    await prompt.waitFor({ timeout: 15_000 });
    await prompt.getByRole("button", { name: "Cancel" }).click();
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });
  });

  test("Close keeps an empty Untitled whose folder holds user files, and still removes a truly empty one", async () => {
    const { page } = shell;
    /** Clicks Close, which must go out without a question, and answers once the empty state is shown. */
    const closeUnasked = async () => {
      const answered = page.waitForResponse((r) => new URL(r.url()).pathname === "/project/close");
      await page.getByRole("button", { name: "Close", exact: true }).click();
      const response = await answered;
      assert.equal(response.status(), 204);
      assert.equal(response.request().headers()["x-project-revision"], undefined, "nobody was asked, so no revision is confirmed");
      await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    };
    /** Opens a new Untitled from the empty state a Close left. */
    const untitledFromNone = async () => {
      const created = await call(client.api.POST("/project/untitled", { headers: openingHeader("none") }));
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
      return created;
    };
    // No cut, page or edit, but a file of the user's in the folder. Before: Close deleted it unasked.
    const kept = await otherClientUntitled("i396-files", 0);
    const note = path.join(kept.folder, "runs", "user-notes.txt");
    await mkdir(path.dirname(note), { recursive: true });
    await writeFile(note, "do not delete me", "utf-8");
    await closeUnasked();
    // The core deletes a discarded folder before it answers, so what is there now stays.
    assert.equal(await readFile(note, "utf-8"), "do not delete me");
    assert.ok(existsSync(path.join(kept.folder, "project.json")), "the project itself is kept too");
    // A truly empty one is still tidied up.
    const empty = await untitledFromNone();
    await closeUnasked();
    assert.equal(existsSync(empty.folder), false, "an untouched untitled project does not pile up");
    await untitledFromNone(); // the later tests start from an open project
  });

  for (const reason of ["new", "close"] as const) {
    for (const choice of ["Save as…", "Don't save", "Cancel"] as const) {
      test(`H2: ${choice} in a ${reason} question about Untitled A does nothing to Untitled B opened meanwhile`, async () => {
        const { app, page } = shell;
        await page.getByTestId("workspace-arrange").click();
        await otherClientUntitled(`h2-${reason}-${choice.length}-a`, 2);
        await page.getByRole("button", { name: reason === "new" ? "New…" : "Close", exact: true }).click();
        const prompt = page.getByTestId("close-untitled");
        await prompt.waitFor();
        // While A's question is open, another client opens Untitled B with content.
        const b = await otherClientUntitled(`h2-${reason}-${choice.length}-b`, 1);
        const target = path.join(work, `h2-${reason}-${choice.length}-target`);
        await stubSaveDialog(app, target);
        const lifecycle = watchLifecycle(page);
        // Before: Save as saved B to A's destination (the save read the project on screen), and Don't save
        // went out (refused only because it named A).
        await prompt.getByRole("button", { name: choice }).click();
        await prompt.waitFor({ state: "hidden", timeout: 10_000 });
        await new Promise((resolve) => setTimeout(resolve, 1_000));
        lifecycle.stop();
        assert.deepEqual(lifecycle.seen, [], "a stale question sends nothing");
        assert.equal(existsSync(target), false, "nothing was saved to A's destination");
        const now = await call(client.api.GET("/project"));
        assert.deepEqual([now.opening, now.folder, now.untitled], [b.opening, b.folder, true], "B is open, untitled, where it was");
      });
    }
  }

  test("H4: Generate held in validation submits nothing once another project is shown", async () => {
    const { page } = shell;
    // A saved project with a gap, and a copy of it in which the same gap exists.
    const a = path.join(work, "h4-a");
    await call(client.api.POST("/project/create", { body: { folder: a }, headers: openingHeader(await opening()) }));
    await page.getByTestId("project-name").filter({ hasText: /^h4-a$/ }).waitFor({ timeout: 15_000 });
    const [c1, c2] = await importTwoCuts("h4-cuts");
    const copy = path.join(work, "h4-b");
    await cp(a, copy, { recursive: true });
    await page.getByTestId("workspace-fill").click();
    await gapRow(page, c1, c2).click();
    await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
    // Validation is answered for A, but its answer reaches the page only after another client opened the
    // copy and the UI shows it. Before: the handler went on and the job went out with the copy's opening,
    // filled in when sent. (Holding the request instead would not show it: the old fill gave validation
    // A's opening, so the core refused that request by itself.)
    const validation = await hold(page, "**/plugins/*/settings/validate", "POST", "response");
    const jobs: Request[] = [];
    // Generation jobs only: B's own gap classification may start when its gap is shown, as it should.
    const watch = (r: Request) => {
      if (r.method() !== "POST" || new URL(r.url()).pathname !== "/jobs") return;
      if ((r.postDataJSON() as { pluginId?: string } | null)?.pluginId === "generate.fake-blend") jobs.push(r);
    };
    page.on("request", watch);
    await page.getByTestId("generate-btn").click();
    await validation.arrived;
    await call(client.api.POST("/project/open", { body: { folder: copy }, headers: openingHeader(await opening()) }));
    await page.getByTestId("project-name").filter({ hasText: /^h4-b$/ }).waitFor({ timeout: 15_000 });
    validation.release();
    await new Promise((resolve) => setTimeout(resolve, 2_000));
    page.off("request", watch);
    assert.deepEqual(jobs.map((r) => r.headers()["x-project-opening"]), [], "no job was submitted for either project");
    const listed = await call(client.api.GET("/jobs"));
    assert.equal(listed.jobs.filter((j) => j.pluginId === "generate.fake-blend").length, 0, "the core ran no generation");
  });

  test("H5: a message A's agent answers late never clears what was typed in B", async () => {
    const { page } = shell;
    await page.getByTestId("workspace-arrange").click();
    await newFakeThread(page);
    await waitIdle(page);
    // The core takes A's message, its answer reaches the page only after B is shown and typed in.
    // Before: the send resolved and the one shared composer cleared B's draft.
    const sent = await hold(page, "**/assistant/prompt", "POST", "response");
    await sendPrompt(page, "a message written in A");
    await sent.arrived;
    await otherClientUntitled("h5-b", 0);
    await page.getByTestId("assistant-input").fill("a draft written in B");
    sent.release();
    await new Promise((resolve) => setTimeout(resolve, 1_500));
    assert.equal(await page.getByTestId("assistant-input").inputValue(), "a draft written in B");
  });

  test("M2: a menu Close clicked for another opening than the one shown is dropped", async () => {
    const { app, page } = shell;
    const before = await opening();
    const lifecycle = watchLifecycle(page);
    await app.evaluate(({ BrowserWindow }, payload) => {
      BrowserWindow.getAllWindows()[0]?.webContents.send("komadirector:event", "menu.command", payload);
    }, { command: "project.close", opening: "an-opening-no-longer-shown" });
    await new Promise((resolve) => setTimeout(resolve, 1_000));
    lifecycle.stop();
    assert.deepEqual(lifecycle.seen, [], "no Close was sent");
    assert.equal(await opening(), before);
    // The user is told; dismissed for the tests that follow.
    await page.getByTestId("command-not-run").filter({ hasText: "Close did not run: the open project had just changed." }).waitFor({ timeout: 5_000 });
    await page.getByTestId("dismiss-command-not-run").click();
  });

  /** Holds the page's reads of the open project, so the UI keeps showing what it showed; returns the release. */
  async function holdProjectReads(page: Page): Promise<() => Promise<void>> {
    let release = () => {};
    const gate = new Promise<void>((resolve) => { release = resolve; });
    const held = async (route: Route) => {
      if (route.request().method() !== "GET") return route.fallback();
      await gate;
      await route.continue().catch(() => undefined); // a read the UI gave up on is already handled
    };
    await page.route("**/project", held);
    return () => unrouteAndWait(page, release);
  }

  test("second review 3: a late Open answer never brings back a project another client closed meanwhile", async () => {
    const { app, page } = shell;
    // A saved project, then no project open.
    const folder = path.join(work, "f3-saved");
    await call(client.api.POST("/project/create", { body: { folder }, headers: openingHeader(await opening()) }));
    await page.getByTestId("project-name").filter({ hasText: /^f3-saved$/ }).waitFor({ timeout: 15_000 });
    await call(client.api.POST("/project/close", { headers: openingHeader(await opening()) }));
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 });
    // Open is answered by the core, but its answer reaches the page only after another client closed the
    // project again and the page read the empty state. Before: the late answer installed the retired
    // opening, and the closed project was on screen until something else made the UI read again.
    await stubOpenDialog(app, [folder]);
    const answer = await hold(page, "**/project/open", "POST", "response");
    await page.getByRole("button", { name: "Open…", exact: true }).click();
    await answer.arrived;
    const opened = await opening();
    await call(client.api.POST("/project/close", { headers: openingHeader(opened) }));
    await page.getByTestId("no-project").waitFor({ timeout: 15_000 }); // the page heard both switches
    // Records any moment the closed project is on screen, also one too short for a locator to see.
    await page.evaluate(() => {
      const w = window as unknown as { __cameBack?: boolean };
      w.__cameBack = false;
      new MutationObserver(() => {
        const name = document.querySelector("[data-testid=project-name]")?.textContent?.trim();
        if (name === "f3-saved") w.__cameBack = true;
      }).observe(document.body, { subtree: true, childList: true, characterData: true });
    });
    answer.release();
    await new Promise((resolve) => setTimeout(resolve, 2_000));
    const cameBack = await page.evaluate(() => (window as unknown as { __cameBack?: boolean }).__cameBack);
    assert.equal(cameBack, false, "the closed project is never shown again");
    assert.equal(await page.getByTestId("no-project").count(), 1);
    // The later tests start from an open project.
    await call(client.api.POST("/project/untitled", { headers: openingHeader("none") }));
    await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor({ timeout: 15_000 });
  });

  test("third review: a first read held for A, then A->B, still ends with B on screen", async () => {
    const { page } = shell;
    const a = await call(client.api.POST("/project/create", { body: { folder: path.join(work, "t3-a") }, headers: openingHeader(await opening()) }));
    await page.getByTestId("project-name").filter({ hasText: /^t3-a$/ }).waitFor({ timeout: 15_000 });
    // The page starts again with A open; its first read of the project is answered (A) but held.
    const frames: string[] = [];
    page.on("websocket", (socket) => socket.on("framereceived", ({ payload }) => { frames.push(String(payload)); }));
    const first = await hold(page, "**/project", "GET", "response");
    await page.reload();
    await first.arrived;
    // Another client opens B: the page hears A->B, and the read it starts for it joins the held one. Before:
    // that one read answered retired A, which was dropped for the state before it (nothing, `null`), and
    // the page showed no project while B was open, with nothing left to read again.
    await call(client.api.POST("/project/create", { body: { folder: path.join(work, "t3-b") }, headers: openingHeader(a.opening) }));
    await until(
      async () => frames.some((f) => f.includes("project.changed") && f.includes(a.opening)),
      (heard) => heard,
      "the page to hear A->B",
    );
    await new Promise((resolve) => setTimeout(resolve, 500)); // the page handles the event
    first.release();
    await page.getByTestId("project-name").filter({ hasText: /^t3-b$/ }).waitFor({ timeout: 15_000 });
    assert.equal(await page.getByTestId("no-project").count(), 0);
  });

  test("second review 4: Don't save refused for a revision the UI has not shown deletes nothing", async () => {
    const { app, page } = shell;
    await page.getByTestId("workspace-arrange").click();
    const a = await otherClientUntitled("f4-a", 1);
    await holdBoxes(app);
    // Another client imports while the UI's reads wait: the core has a revision the user has not seen.
    // Before: the refused Don't save read that revision itself and asked the same question again, so a
    // second Don't save deleted the import the user never saw.
    const releaseReads = await holdProjectReads(page);
    try {
      const files = await writeImages(path.join(work, "f4-late"), 1, "f4late");
      await call(client.api.POST("/cuts/import", { body: { files }, headers: openingHeader(a.opening) }));
      await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });
      await answerBox(app, 0, 1); // Don't save, for the revision on screen
      await until(() => boxes(app), (b) => b.length === 2, "the shell's answer to the refused Don't save", 15_000);
      await answerBox(app, 1, 1); // what was the same question before
      await new Promise((resolve) => setTimeout(resolve, 1_000));
      assert.ok(existsSync(a.folder), "the untitled project with the unseen import is kept");
      assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "the window stays open");
      assert.equal((await boxes(app))[1]?.message, "The open project changed.");
    } finally {
      await releaseReads();
    }
    await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor({ timeout: 15_000 });
  });

  test("second review 5: a late Undo from the last project leaves the import notice of the one shown", async () => {
    const { app, page } = shell;
    await page.getByTestId("workspace-arrange").click();
    await otherClientUntitled("f5-a", 0);
    await stubOpenDialog(app, await writeImages(path.join(work, "f5-a-files"), 1, "f5a"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("import-undo").waitFor({ timeout: 15_000 });
    // A's Undo is answered by the core, but the answer reaches the page only after B is shown and has its
    // own import. Before: the late answer cleared B's notice (and B's Undo waited on A's).
    const undo = await hold(page, "**/cuts/import/undo", "POST", "response");
    await page.getByTestId("import-undo").click();
    await undo.arrived;
    await otherClientUntitled("f5-b", 0);
    await stubOpenDialog(app, await writeImages(path.join(work, "f5-b-files"), 1, "f5b"));
    await page.getByTestId("import-files").click();
    await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor({ timeout: 15_000 });
    await page.getByTestId("import-undo").waitFor({ timeout: 15_000 });
    undo.release();
    await new Promise((resolve) => setTimeout(resolve, 1_500));
    assert.equal(await page.getByTestId("import-undo").count(), 1, "B's notice and its Undo stay");
    assert.equal(await page.getByTestId("import-undo").isEnabled(), true, "B's Undo does not wait for A's");
  });

  test("H3: with the UI behind the core's announcement, the shell does not ask about the announced project", async () => {
    const { app, page } = shell;
    await page.getByTestId("workspace-arrange").click();
    await otherClientUntitled("h3-a", 2);
    await holdBoxes(app);
    // The UI's reads of the open project wait, so it keeps showing A while another client opens and fills
    // Untitled B and the core announces B to the shell. Before: the close question was about B (the
    // announcement), and Don't save discarded B.
    let releaseReads = () => {};
    const gate = new Promise<void>((resolve) => { releaseReads = resolve; });
    const heldReads = async (route: Route) => {
      if (route.request().method() !== "GET") return route.fallback();
      await gate;
      // A read the UI gave up on while it waited (a newer one replaced it) is already handled.
      await route.continue().catch(() => undefined);
    };
    await page.route("**/project", heldReads);
    let created!: { opening: string; folder: string };
    try {
      created = await call(client.api.POST("/project/untitled", { headers: openingHeader(await opening()) }));
      const files = await writeImages(path.join(work, "h3-b"), 1, "h3b");
      await call(client.api.POST("/cuts/import", { body: { files }, headers: openingHeader(created.opening) }));
      await until(
        () => app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { coreOpening(): string | null } }).__komaDirectorTest.coreOpening()),
        (announced) => announced === created.opening,
        "the shell to hear of B",
      );
      await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });
      await until(() => boxes(app), (b) => b.length === 1, "the shell's answer to the close");
      assert.equal((await boxes(app))[0]?.message, "The open project changed.", "no Save / Don't save question about B");
      await answerBox(app, 0, 0);
    } finally {
      await unrouteAndWait(page, releaseReads);
    }
    assert.ok(existsSync(created.folder), "B is kept");
    assert.equal(await opening(), created.opening);
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length), 1, "the window stays open");
    await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor({ timeout: 15_000 });
  });

  test("H3: Close anyway names the untitled project, so a project opened while it was asked is not quit", async () => {
    const { app } = shell;
    const a = await call(client.api.GET("/project"));
    assert.ok(a.untitled && a.hasContent);
    await holdBoxes(app);
    // Don't save fails for a reason other than the opening (the test makes the core's Close fail once), so
    // the shell offers Close anyway. While that question is up, another client opens project A.
    await writeFile(path.join(hooks, "closefail.armed"), "armed", "utf-8");
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]?.close(); });
    await answerBox(app, 0, 1); // Don't save
    await until(() => boxes(app), (b) => b.length === 2, "the Close anyway question");
    assert.equal((await boxes(app))[1]?.message, "The untitled project could not be discarded.");
    await call(client.api.POST("/project/open", { body: { folder: projectA }, headers: openingHeader(a.opening) }));
    await until(async () => (await call(client.api.GET("/project"))).folder, (f) => f === projectA, "A to be open");
    // Close anyway. Before: the quit named whatever was announced by then (A) and the app quit with it.
    await answerBox(app, 1, 1);
    await until(() => boxes(app), (b) => b.length === 3, "the quit's refusal");
    assert.equal((await boxes(app))[2]?.message, "The app did not quit.");
    await answerBox(app, 2, 0);
    assert.equal((await call(client.api.GET("/project"))).folder, projectA, "A stays open");
    assert.ok(existsSync(a.folder), "the untitled project is kept for the next launch");
  });
});
