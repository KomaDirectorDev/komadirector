// Assistant message box draft protection across Chromium and WebKit with the mock shell:
// unsent text, attachments, and a first message waiting for the agent to start are kept across closing and
// reopening the assistant dock (and across workspace switches and Save as), stop New/Open/Close/quit through
// `leave()` without a second dialog, clear after a switch or a successful send, and remain after a failed send.
// A message that could not be sent comes back in front of what was written meanwhile, and the dock says why.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page, Route } from "playwright-core";
import {
  BROWSERS,
  type Env,
  browserNames,
  fetchRoute,
  openUi,
  projectSwitch,
  projectWithCuts,
  saveOnFailure,
  settleShownGap,
  startEnv,
  unrouteAndWait,
  writeImages,
} from "./harness.ts";

interface CloseAnswer { proceed: boolean; unapplied?: string[] }
type Driver = {
  stubOpenDialog(paths: string[] | null | Promise<string[] | null>): void;
  stubSaveDialog(path: string | null): void;
  clickMenu(command: string): void;
  closeWindow(saved?: boolean): Promise<CloseAnswer>;
};
type WithDriver = { __komaDirectorMockDriver: Driver };

const coreDir = path.resolve(import.meta.dirname, "../../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const AGAIN_AFTER_MS = 1_000;
const DRAFT_LABEL = "the assistant message (Send)";
const SENDING_LABEL = "an assistant message still being sent";
const WAITING_LABEL = "an assistant message waiting for the agent";

/** An agent that never answers, so its start goes on until it is stopped. */
const silentAgent = [developmentCore(coreDir).python, "-c", "import sys; sys.stdin.buffer.read()"];

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

for (const name of browserNames) {
  describe(`assistant draft protection (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let other: string;
    let count = 0;

    afterEach(saveOnFailure(() => page, `assistant-draft (${name})`));
    afterEach(async () => {
      await unrouteAndWait(page);
    });

    before(async () => {
      env = await startEnv();
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
      await projectWithCuts(env, 2);
      other = (await call(env.client.api.GET("/project"))).folder;
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
    });

    after(async () => {
      await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      await browser?.close();
      await env?.close();
    });

    const clickMenu = (command: string) =>
      page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
    const stubOpen = (folder: string) =>
      page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), folder);
    const stubSave = (folder: string) =>
      page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubSaveDialog(f), folder);
    const closeWindow = (saved?: boolean) =>
      page.evaluate((s) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.closeWindow(s), saved);
    const project = () => call(env.client.api.GET("/project"));
    const input = () => page.getByTestId("assistant-input");
    const notice = () => page.getByTestId("save-notice");
    const says = (text: string | RegExp) =>
      page.locator("[data-testid=save-notice][data-kind=failed]").filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const names = (label: string) => says(`Not applied yet, so not saved: ${label}. Do it again to leave without saving it.`);
    const shows = (text: string | RegExp) => page.getByTestId("project-name").filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const noProject = () => page.getByTestId("no-project").waitFor({ timeout: 10_000 });
    const read = () => page.waitForTimeout(AGAIN_AFTER_MS + 100);

    const openDock = async () => {
      if ((await page.getByTestId("assistant-dock").count()) === 0) {
        await page.getByTestId("assistant-indicator").click();
      }
      await input().waitFor({ timeout: 15_000 });
    };

    const closeDock = async () => {
      if ((await page.getByTestId("assistant-dock").count()) === 0) return;
      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-close").click();
      await page.getByTestId("assistant-dock").waitFor({ state: "detached", timeout: 10_000 });
    };

    const showFill = async () => {
      const { folder, untitled } = await project();
      await shows(untitled ? /^Untitled$/ : path.basename(folder));
      await clickMenu("workspace.fill");
      await settleShownGap(env, page);
    };

    const startSaved = async () => {
      await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      await projectWithCuts(env, 2);
      await showFill();
      await openDock();
      await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    };

    const startUntitled = async () => {
      await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      await call(env.client.api.POST("/project/open", { body: { folder: other } }));
      await shows(path.basename(other));
      await call(env.client.api.POST("/project/untitled"));
      const images = await writeImages(path.join(env.work, `untitled-${(count += 1)}`), 2);
      await call(env.client.api.POST("/cuts/import", { body: { files: images } }));
      await showFill();
      await openDock();
      await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
    };

    const attachCutByMention = async () => {
      await input().focus();
      await input().type("@img001");
      await page.getByTestId("mention-option").first().click();
      await page.getByTestId("assistant-chip").first().waitFor({ timeout: 5_000 });
    };

    const sendError = () => page.getByTestId("assistant-send-error");
    const isReady = () => page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
    const refusal = (message: string) => ({
      status: 400,
      contentType: "application/json",
      headers: { "Access-Control-Allow-Origin": env.origin },
      body: JSON.stringify({ error: { type: "AssistantError", message } }),
    });
    /** Until the page has drawn what it knows now. */
    const drawn = () => page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));

    /** Sends `text`, holds its `step` request, does `meanwhile`, then ends the request with `end`; returns how many were made until `settled`. */
    const heldSend = async (
      step: "start" | "prompt", text: string, meanwhile: () => Promise<unknown>, end: (route: Route) => Promise<unknown>,
      settled: () => Promise<unknown> = () => Promise.resolve(),
    ): Promise<number> => {
      let requests = 0;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      const asked = page.waitForRequest(`**/assistant/${step}`, { timeout: 30_000 });
      await page.route(`**/assistant/${step}`, async (route) => {
        if (route.request().method() === "POST") requests += 1;
        await gate;
        await end(route);
      });
      try {
        await input().fill(text);
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
        await input().press("Enter");
        await asked;
        await meanwhile();
        release();
        await settled();
      } finally {
        await unrouteAndWait(page, release);
      }
      return requests;
    };

    test("empty box or spaces-only asks nothing on New, Open, Close, and quit", async () => {
      await startSaved();
      await input().fill("   \n\t  ");
      assert.equal((await closeWindow()).proceed, true);
      await projectSwitch(page, "close", () => clickMenu("project.close"));
      await noProject();
    });

    test("closing and reopening the dock keeps text and attachments without asking, and workspace switches keep them", async () => {
      await startSaved();
      await input().fill("keep this draft ");
      await attachCutByMention();
      assert.equal(await page.getByTestId("assistant-chip").count(), 1);

      await clickMenu("workspace.arrange");
      await page.locator("[data-testid=workspace-arrange][aria-pressed=true]").waitFor({ timeout: 5_000 });
      assert.equal(await notice().count(), 0, "workspace switch must not stop for assistant draft");
      assert.equal(await input().inputValue(), "keep this draft ");
      assert.equal(await page.getByTestId("assistant-chip").count(), 1);

      await closeDock();
      assert.equal(await notice().count(), 0, "closing the dock asks nothing");
      await openDock();
      assert.equal(await input().inputValue(), "keep this draft ");
      assert.equal(await page.getByTestId("assistant-chip").count(), 1);
    });

    test("New, Open, Close and quit stop once for unsent text and attachments; doing it again switches with an empty box", async () => {
      await startSaved();
      await input().fill("unsent instructions ");
      await attachCutByMention();

      // New stops once
      await clickMenu("project.new");
      await names(DRAFT_LABEL);
      assert.equal(await input().inputValue(), "unsent instructions ");
      assert.equal(await page.getByTestId("assistant-chip").count(), 1);

      // Quit stops once
      await page.getByTestId("dismiss-save-notice").click();
      assert.equal((await closeWindow()).proceed, false);
      await names(DRAFT_LABEL);
      assert.equal(await input().inputValue(), "unsent instructions ");

      // Open stops once, then asked again goes on and the new project starts empty
      await page.getByTestId("dismiss-save-notice").click();
      await stubOpen(other);
      await clickMenu("project.open");
      await names(DRAFT_LABEL);
      await read();
      await projectSwitch(page, "open", () => clickMenu("project.open"));
      await shows(path.basename(other));
      assert.equal(await input().inputValue(), "", "new project starts with an empty box");
      assert.equal(await page.getByTestId("assistant-chip").count(), 0, "attachments never move to another project");
    });

    test("attachments alone (with empty or spaces-only text) still stop leaving, even while the dock is closed", async () => {
      await startSaved();
      await attachCutByMention();
      await input().fill("   ");
      await closeDock();

      assert.equal((await closeWindow()).proceed, false);
      await names(DRAFT_LABEL);
      await read();
      assert.equal((await closeWindow()).proceed, true);
    });

    test("Save and direct Save as do not mention chat text; Untitled Close names it in the existing dialog", async () => {
      // B2: On a saved project, Save says "Saved." even while text is in the assistant box.
      await startSaved();
      await input().fill("chat text is not project content");
      await clickMenu("project.save");
      await page.locator("[data-testid=save-notice][data-kind=saved]").filter({ hasText: "Saved." }).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "chat text is not project content");

      await startUntitled();
      await input().fill("keep across save as");

      // Untitled Close names the unsent assistant message in the existing CloseUntitledDialog
      await clickMenu("project.close");
      const dialog = page.getByTestId("close-untitled");
      await dialog.getByTestId("close-untitled-unapplied").filter({ hasText: `Not applied yet, so not saved: ${DRAFT_LABEL}.` }).waitFor();
      await dialog.getByRole("button", { name: "Cancel" }).click();
      assert.equal(await input().inputValue(), "keep across save as");

      // Direct Save as keeps the text and does not show a save-notice mentioning the chat box
      const target = path.join(env.work, `saved-copy-${(count += 1)}`);
      await stubSave(target);
      // The notice is decided after the new name shows: wait for the end of the command, and for its drawing.
      const saved = page.waitForEvent("console", { predicate: (m) => m.text() === "project: save-as finished", timeout: 30_000 });
      await clickMenu("project.saveAs");
      await saved;
      await shows(path.basename(target));
      await drawn();
      assert.equal(await input().inputValue(), "keep across save as");
      assert.equal(await notice().count(), 0, "direct Save as must not mention the assistant chat box");
    });

    test("sent message no longer counts; failed send keeps text and still counts; typing during normal send keeps newer text", async () => {
      await startSaved();
      await input().fill("hello");
      await input().press("Enter");
      await entries(page, "agent").first().waitFor({ timeout: 30_000 });
      await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
      await input().and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "");
      assert.equal((await closeWindow()).proceed, true, "sent message no longer counts");

      // A1: Typing while a normal send request is open keeps the newer text after the send completes.
      let releasePrompt!: () => void;
      const promptGate = new Promise<void>((resolve) => (releasePrompt = resolve));
      const promptAsked = page.waitForRequest("**/assistant/prompt", { timeout: 10_000 });
      await page.route("**/assistant/prompt", async (route) => {
        await promptGate;
        await route.continue();
      });
      const repliesBefore = await entries(page, "agent").count();
      try {
        await input().fill("hello");
        await input().press("Enter");
        await promptAsked;
        await input().fill("typed while sending");
      } finally {
        await unrouteAndWait(page, releasePrompt);
      }
      await entries(page, "agent").nth(repliesBefore).waitFor({ timeout: 30_000 });
      await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "typed while sending", "newer text typed while sending must not be cleared");
      assert.equal((await closeWindow()).proceed, false, "newer text still counts as a draft");
      await names(DRAFT_LABEL);

      // Failed send leaves text in box and still counts (B3: wait for the response, no fixed sleep).
      await page.route("**/assistant/prompt", (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "AssistantError", message: "prompt failed" } }),
      }));
      await input().fill("this will fail");
      await input().press("Enter");
      await sendError().filter({ hasText: "prompt failed" }).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "this will fail");
      assert.equal((await closeWindow()).proceed, false, "failed send still counts");
      await names(DRAFT_LABEL);
    });

    test("waiting first message: typing during wait names both and keeps newer text; dock close preserves it", async () => {
      await startSaved();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      const startAsked = page.waitForRequest("**/assistant/start", { timeout: 10_000 });
      await page.route("**/assistant/start", async (route) => {
        await gate;
        await route.continue();
      });

      try {
        await input().fill("hello");
        await input().press("Enter");
        await startAsked;

        // Leaving stops and names the waiting message
        assert.equal((await closeWindow()).proceed, false);
        await names(WAITING_LABEL);

        // A1: Typing newer text and attaching a cut while waiting names BOTH in the leave notice
        await page.getByTestId("dismiss-save-notice").click();
        await input().fill("follow-up draft ");
        await attachCutByMention();
        assert.equal((await closeWindow()).proceed, false);
        await says(WAITING_LABEL);
        await says(DRAFT_LABEL);

        // Closing the dock while the agent is still starting must not drop the waiting message or newer draft
        await closeDock();
      } finally {
        await unrouteAndWait(page, release);
      }

      // Reopen the dock: the first message was delivered, while the newer text & cut stayed in the box
      await openDock();
      await entries(page, "agent").first().waitFor({ timeout: 30_000 });
      await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "follow-up draft ", "newer text typed while waiting must stay");
      assert.equal(await page.getByTestId("assistant-chip").count(), 1, "cut attached while waiting must stay");
      if (await notice().count()) await page.getByTestId("dismiss-save-notice").click();
      assert.equal((await closeWindow()).proceed, false, "newer draft still counts after waiting message went out");
      await names(DRAFT_LABEL);
    });

    test("failed start keeps draft and clears waiting; switching project during start drops waiting without sending (B3)", async () => {
      // Failed start through the hook
      await startSaved();
      await page.route("**/assistant/start", (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "AssistantError", message: "start failed" } }),
      }));
      await input().fill("start will fail");
      await input().press("Enter");
      // Shown once the page has dealt with the answer, so the message no longer waits.
      await sendError().filter({ hasText: "start failed" }).waitFor({ timeout: 10_000 });
      await unrouteAndWait(page);
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 5_000 });
      assert.equal(await input().inputValue(), "start will fail");
      assert.equal((await closeWindow()).proceed, false);
      await names(DRAFT_LABEL);

      // Switching project while start is in flight drops the waiting message and never sends it
      await startSaved();
      let promptCalls = 0;
      await page.route("**/assistant/prompt", async (route) => {
        promptCalls += 1;
        await route.continue();
      });
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      let started!: () => void;
      const startDone = new Promise<void>((resolve) => (started = resolve));
      // The core starts the agent in the old project; the page gets that answer only after the switch.
      await page.route("**/assistant/start", async (route) => {
        const response = await fetchRoute(route);
        started();
        await gate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("switch during start");
        await input().press("Enter");
        await startDone;
        await clickMenu("project.new");
        await names(WAITING_LABEL);
        await read();
        await projectSwitch(page, "untitled", () => clickMenu("project.new"));
        await shows(/^Untitled$/);
        const answered = page.waitForResponse("**/assistant/start", { timeout: 10_000 });
        release();
        await answered;
        await page.unroute("**/assistant/start");
        // An agent that is ready in the new project is what a message still waiting would go to. Requests are counted
        // until then.
        await page.getByTestId("assistant-new-thread").click();
        await isReady();
        await drawn();
        assert.equal(await input().inputValue(), "", "new project starts empty");
        assert.equal(promptCalls, 0, "waiting message from old project must not be sent");
        assert.equal(await entries(page, "user").count(), 0);
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.equal((await closeWindow()).proceed, true);
    });

    test("a first message comes back in front of newer text when the start is refused, the agent is stopped or its send is refused", async () => {
      await startSaved();
      // The start is refused. The dock is closed meanwhile: the reason is there when it opens again.
      await heldSend("start", "hello ", async () => {
        await input().fill("second ");
        await attachCutByMention();
        await closeDock();
      }, (route) => route.fulfill(refusal("the agent command was not found")));
      await openDock();
      await sendError().filter({ hasText: "the agent command was not found" }).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "hello \nsecond ");
      assert.equal(await page.getByTestId("assistant-chip").count(), 1);

      // The user stops the agent while it starts. The cut was in the message and is still in the box: it stays once.
      await heldSend("start", "stop me", () => input().fill("after stop"), (route) =>
        route.continue({ postData: JSON.stringify({ ...route.request().postDataJSON(), command: silentAgent }) }));
      await page.getByTestId("assistant-state").and(page.locator("[data-state=starting]")).waitFor({ timeout: 10_000 });
      assert.equal(await sendError().count(), 0, "a new try clears the last error");
      assert.equal(await input().inputValue(), "after stop");
      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-stop").click();
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 30_000 });
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "stop me\nafter stop");
      assert.equal(await page.getByTestId("assistant-chip").count(), 1, "no attachment twice");

      // The agent becomes ready, but the core refuses the message.
      const requests = await heldSend("prompt", "refused", () => input().fill("newer"), (route) => route.fulfill(refusal("the agent is not ready")));
      await sendError().filter({ hasText: "the agent is not ready" }).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "refused\nnewer");
      assert.equal(requests, 1);
      assert.equal(await entries(page, "user").count(), 0);
    });

    test("a refused send comes back in front of newer text; one sent never does; a lost connection sends nothing again", async () => {
      await startSaved();
      await page.getByTestId("assistant-new-thread").click();
      await isReady();

      // Enter pressed again while the message is on its way sends it once.
      const twice = await heldSend("prompt", "hello", () => input().press("Enter"), (route) => route.continue());
      await entries(page, "agent").first().waitFor({ timeout: 30_000 });
      await isReady();
      assert.equal(twice, 1);
      assert.equal(await entries(page, "user").count(), 1);
      await input().and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
      await drawn();
      assert.equal(await input().inputValue(), "", "a message that went out never comes back");
      assert.equal(await sendError().count(), 0);

      await heldSend("prompt", "refused", () => input().fill("newer"), (route) => route.fulfill(refusal("the agent is still working")));
      await sendError().filter({ hasText: "the agent is still working" }).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "refused\nnewer");

      const lost = await heldSend("prompt", "unknown", () => input().fill("later"), (route) => route.abort("connectionreset"), async () => {
        // Counted until the note is there, so a request made again by itself counts too.
        await sendError().filter({ hasText: "It may have reached the agent" }).waitFor({ timeout: 10_000 });
        await drawn();
      });
      assert.equal(await input().inputValue(), "unknown\nlater");
      assert.equal(lost, 1, "never sent again by itself");

      // Refused only after a project switch: nothing comes into the next project's box.
      const refused = page.waitForEvent("console", { predicate: (m) => m.text() === "assistant: sending a message failed", timeout: 60_000 });
      await heldSend("prompt", "old project", async () => {
        await input().fill("typed in the old project");
        await clickMenu("project.new");
        await says(SENDING_LABEL);
        await says(DRAFT_LABEL);
        await read();
        await projectSwitch(page, "untitled", () => clickMenu("project.new"));
        await shows(/^Untitled$/);
        await input().fill("new project");
      }, (route) => route.fulfill(refusal("the project changed")));
      await refused;
      await drawn();
      assert.equal(await input().inputValue(), "new project");
      assert.equal(await sendError().count(), 0);
    });

    test("a first message that went out does not come back when the agent ends before the answer arrives", async () => {
      await startSaved();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      // The core takes the message; the page gets the answer only after the agent has ended.
      await page.route("**/assistant/prompt", async (route) => {
        const response = await fetchRoute(route);
        await gate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("exit");
        await input().press("Enter");
        await input().fill("newer");
        await page.getByTestId("assistant-error").waitFor({ timeout: 30_000 });
        await drawn();
        assert.equal(await input().inputValue(), "newer");
        const answered = page.waitForResponse("**/assistant/prompt", { timeout: 10_000 });
        release();
        await answered;
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
        assert.equal(await input().inputValue(), "newer", "a message that went out never comes back");
        assert.equal(await entries(page, "user").count(), 1);
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("a slow send answer that arrives after the reply never sends twice, keeps newer text, and clears on the answer", async () => {
      await startSaved();

      // 1. First message (starts the agent): hold the HTTP answer until the reply finishes and status is ready again.
      await attachCutByMention();
      let firstRequests = 0;
      let releaseFirst!: () => void;
      const firstGate = new Promise<void>((resolve) => (releaseFirst = resolve));
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        firstRequests += 1;
        const response = await fetchRoute(route);
        await firstGate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("hello");
        await input().press("Enter");
        await entries(page, "agent").first().waitFor({ timeout: 30_000 });
        await isReady();
        assert.equal(firstRequests, 1, "ready -> busy -> ready must not flush the first message twice");
        assert.equal(await page.getByTestId("assistant-send").isDisabled(), true, "Send stays disabled until the answer arrives");
        await input().press("Enter");
        await drawn();
        assert.equal(firstRequests, 1, "a second Enter while the first message's answer is held must not send again");
        assert.equal(await entries(page, "user").count(), 1);
      } finally {
        await unrouteAndWait(page, releaseFirst);
      }
      await page.getByTestId("assistant-chips").waitFor({ state: "detached", timeout: 10_000 });
      await input().and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "");
      assert.equal(await page.getByTestId("assistant-chip").count(), 0);
      assert.equal(firstRequests, 1);

      // 2. Normal send to a ready agent: hold the HTTP answer until ready again; Enter and Send stay blocked,
      //    newer text typed meanwhile is kept, and can be sent once the first answer arrives.
      await attachCutByMention();
      const repliesBefore = await entries(page, "agent").count();
      const usersBefore = await entries(page, "user").count();
      let secondRequests = 0;
      let releaseSecond!: () => void;
      const secondGate = new Promise<void>((resolve) => (releaseSecond = resolve));
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        secondRequests += 1;
        const response = await fetchRoute(route);
        await secondGate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("hello");
        await input().press("Enter");
        await entries(page, "agent").nth(repliesBefore).waitFor({ timeout: 30_000 });
        await isReady();
        assert.equal(await page.getByTestId("assistant-send").isDisabled(), true, "Send stays disabled while the answer is held");
        await input().press("Enter");
        await drawn();
        assert.equal(secondRequests, 1, "a second Enter while the answer is held must not send again");
        assert.equal(await entries(page, "user").count(), usersBefore + 1);

        await input().fill("hello follow-up");
        assert.equal(await page.getByTestId("assistant-send").isDisabled(), true);
        await input().press("Enter");
        await drawn();
        assert.equal(secondRequests, 1, "newer text cannot go out until the first send has its answer");
      } finally {
        await unrouteAndWait(page, releaseSecond);
      }
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      assert.equal(await input().inputValue(), "hello follow-up", "newer text typed while the answer was held is kept");
      await input().press("Enter");
      await entries(page, "agent").nth(repliesBefore + 1).waitFor({ timeout: 30_000 });
      await isReady();
      await page.getByTestId("assistant-chips").waitFor({ state: "detached", timeout: 10_000 });
      await input().and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
      assert.equal(await entries(page, "user").count(), usersBefore + 2);

      // 3. A send left open by a project switch never blocks the next project, and once the core echoed
      //    the message in the conversation, New does not stop to name it as unsaved.
      let releaseOld!: () => void;
      const oldGate = new Promise<void>((resolve) => (releaseOld = resolve));
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        const response = await fetchRoute(route);
        await oldGate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("hello left open");
        await input().press("Enter");
        await entries(page, "agent").nth(repliesBefore + 2).waitFor({ timeout: 30_000 });
        await projectSwitch(page, "untitled", () => clickMenu("project.new"));
        await shows(/^Untitled$/);
        await drawn();
        assert.equal(await notice().count(), 0, "received message must not trigger an unsaved notice");
        await input().fill("hello in next project");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
        assert.equal(await page.getByTestId("assistant-send").isDisabled(), false, "a send left open by a switch never blocks the next project");
      } finally {
        await unrouteAndWait(page, releaseOld);
      }
    });

    test("Sending… shows without shifting layout or focus, and a received message is not named on New while its answer waits", async () => {
      await startSaved();
      await page.getByTestId("assistant-new-thread").click();
      await isReady();

      const sendingStatus = page.getByTestId("assistant-sending");
      assert.equal(await sendingStatus.getAttribute("role"), "status");
      assert.equal(await sendingStatus.getAttribute("aria-live"), "polite");
      assert.equal(await sendingStatus.textContent(), "");

      // 1. Before the core receives the message (request held before reaching core), New still names it.
      let releaseBefore!: () => void;
      const beforeGate = new Promise<void>((resolve) => (releaseBefore = resolve));
      const beforeAsked = page.waitForRequest("**/assistant/prompt", { timeout: 10_000 });
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        await beforeGate;
        await route.fulfill(refusal("prompt failed before core"));
      });
      try {
        await input().fill("not received yet");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 5_000 });
        await input().focus();
        const editorBefore = await page.getByTestId("assistant-editor").boundingBox();
        const sendBefore = await page.getByTestId("assistant-send").boundingBox();
        await input().press("Enter");
        await beforeAsked;
        await sendingStatus.filter({ hasText: "Sending…" }).waitFor({ timeout: 5_000 });
        assert.equal(await page.evaluate(() => document.activeElement?.getAttribute("data-testid")), "assistant-input", "focus stays in composer");
        const editorDuring = await page.getByTestId("assistant-editor").boundingBox();
        const sendDuring = await page.getByTestId("assistant-send").boundingBox();
        assert.deepEqual(editorDuring, editorBefore, "Sending… must not move the editor layout");
        assert.deepEqual(sendDuring, sendBefore, "Sending… must not move the Send button");

        await clickMenu("project.new");
        await names(DRAFT_LABEL);
        await page.getByTestId("dismiss-save-notice").click();
      } finally {
        await unrouteAndWait(page, releaseBefore);
      }
      await sendError().filter({ hasText: "prompt failed before core" }).waitFor({ timeout: 10_000 });
      assert.equal(await sendingStatus.textContent(), "");
      assert.equal(await input().inputValue(), "not received yet", "failed send keeps text in box");

      // 2. Once the core echoes the message in the conversation (answer held after core handled it),
      //    Sending… shows, Enter does not send twice, quitting still names it, and New switches without naming it.
      //    Messages below start with "hello" because fake_acp_agent.py only replies to first words it knows.
      let requests = 0;
      let releaseHeld!: () => void;
      const heldGate = new Promise<void>((resolve) => (releaseHeld = resolve));
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        requests += 1;
        const response = await fetchRoute(route);
        await heldGate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("hello received before answer");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 5_000 });
        await input().press("Enter");
        await entries(page, "agent").first().waitFor({ timeout: 30_000 });
        await isReady();
        await sendingStatus.filter({ hasText: "Sending…" }).waitFor({ timeout: 5_000 });
        await input().press("Enter");
        await drawn();
        assert.equal(requests, 1, "second Enter must not send twice");

        // Quitting still names the message while its request waits.
        assert.equal((await closeWindow()).proceed, false, "quitting still names an echoed send while its request waits");
        await names(DRAFT_LABEL);
        await page.getByTestId("dismiss-save-notice").click();

        await projectSwitch(page, "untitled", () => clickMenu("project.new"));
        await shows(/^Untitled$/);
        await drawn();
        assert.equal(await notice().count(), 0, "received message must not be named as unsaved on New");
      } finally {
        await unrouteAndWait(page, releaseHeld);
      }

      // 3. Close on a saved project also switches cleanly without naming a received message.
      await startSaved();
      await page.getByTestId("assistant-new-thread").click();
      await isReady();
      let releaseClose!: () => void;
      const closeGate = new Promise<void>((resolve) => (releaseClose = resolve));
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        const response = await fetchRoute(route);
        await closeGate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("hello close after echo");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 5_000 });
        await input().press("Enter");
        await entries(page, "agent").first().waitFor({ timeout: 30_000 });
        await isReady();
        await projectSwitch(page, "close", () => clickMenu("project.close"));
        await noProject();
        await drawn();
        assert.equal(await notice().count(), 0, "received message must not be named as unsaved on Close");
      } finally {
        await unrouteAndWait(page, releaseClose);
      }

      // 4. First message (starts the agent): once echoed while the answer waits, quitting still names it
      //    and New switches cleanly without naming it.
      await startSaved();
      let releaseFirst!: () => void;
      const firstGate = new Promise<void>((resolve) => (releaseFirst = resolve));
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        const response = await fetchRoute(route);
        await firstGate;
        await route.fulfill({ response });
      });
      try {
        await input().fill("hello first message after echo");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
        await input().press("Enter");
        await entries(page, "agent").first().waitFor({ timeout: 30_000 });
        await isReady();
        assert.equal((await closeWindow()).proceed, false, "quitting still names an echoed first message while its request waits");
        await names(WAITING_LABEL);
        await page.getByTestId("dismiss-save-notice").click();

        await projectSwitch(page, "untitled", () => clickMenu("project.new"));
        await shows(/^Untitled$/);
        await drawn();
        assert.equal(await notice().count(), 0, "received first message must not be named as unsaved on New");
      } finally {
        await unrouteAndWait(page, releaseFirst);
      }
    });

    /** Sends `text`: its request reaches the core after `reach()`, and the page gets the answer after `answer()`. */
    const stepwiseSend = async (text: string): Promise<{ reach: () => void; answer: () => void; done: () => Promise<void> }> => {
      let reach!: () => void;
      let answer!: () => void;
      const reached = new Promise<void>((resolve) => (reach = resolve));
      const answered = new Promise<void>((resolve) => (answer = resolve));
      const asked = page.waitForRequest("**/assistant/prompt", { timeout: 30_000 });
      await page.route("**/assistant/prompt", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        await reached;
        const response = await fetchRoute(route);
        await answered;
        await route.fulfill({ response });
      });
      await input().fill(text);
      await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
      await input().press("Enter");
      await asked;
      return { reach, answer, done: () => unrouteAndWait(page, () => { reach(); answer(); }) };
    };

    for (const [what, label] of [
      ["in the box", DRAFT_LABEL],
      ["the box no longer holds", SENDING_LABEL],
      ["waiting for the agent", WAITING_LABEL],
    ] as const) {
      test(`quitting stops once for a message ${what}, also when it appears in the conversation meanwhile`, async () => {
        await startSaved();
        if (label !== WAITING_LABEL) {
          await page.getByTestId("assistant-new-thread").click();
          await isReady();
        }
        const send = await stepwiseSend("hello slow save");
        try {
          if (label === SENDING_LABEL) await input().fill("");
          assert.equal((await closeWindow()).proceed, false);
          await names(label);
          send.reach();
          await entries(page, "user").filter({ hasText: "hello slow save" }).waitFor({ timeout: 30_000 });
          await entries(page, "agent").first().waitFor({ timeout: 30_000 });
          await drawn();
          await read();
          assert.equal(await notice().count(), 1, "the message is still not saved, so the notice stays");
          assert.equal((await closeWindow()).proceed, true, "quitting again must not stop one more time");
          // The window stays open here. The answer says that the message is saved: nothing is lost any more.
          assert.equal((await closeWindow()).proceed, false);
          send.answer();
          await notice().waitFor({ state: "detached", timeout: 10_000 });
          assert.equal((await closeWindow()).proceed, true);
        } finally {
          await send.done();
        }
      });
    }

    test("the notice of New goes away when the message it named appears in the conversation", async () => {
      await startSaved();
      await page.getByTestId("assistant-new-thread").click();
      await isReady();
      const send = await stepwiseSend("hello then New");
      try {
        await clickMenu("project.new");
        await names(DRAFT_LABEL);
        send.reach();
        await entries(page, "user").filter({ hasText: "hello then New" }).waitFor({ timeout: 30_000 });
        await notice().waitFor({ state: "detached", timeout: 10_000 });
        await projectSwitch(page, "untitled", () => clickMenu("project.new"));
        await shows(/^Untitled$/);
      } finally {
        await send.done();
      }
    });

    test("Sending… shows only for a send that takes longer than 0.3 s", async () => {
      await startSaved();
      await page.getByTestId("assistant-new-thread").click();
      await isReady();
      const status = page.getByTestId("assistant-sending");
      /** Lets the page's clock run on, then what React has scheduled for it: that goes by messages, not by the clock. */
      const pass = async (ms: number) => {
        await page.clock.runFor(ms);
        await page.evaluate(async () => {
          for (let i = 0; i < 5; i += 1) {
            await new Promise<void>((resolve) => {
              const { port1, port2 } = new MessageChannel();
              port1.onmessage = () => {
                port1.close();
                resolve();
              };
              port2.postMessage(null);
            });
          }
        });
      };
      // The page's clock stands still from here, so the speed of this computer does not matter.
      await page.clock.install();
      await page.clock.pauseAt(Date.now() + 1_000);
      try {
        // Answered before the time is up: never shown.
        const quick = await stepwiseSend("hello quick");
        try {
          await pass(250);
          assert.equal(await status.textContent(), "");
        } finally {
          await quick.done();
        }
        await input().and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
        await pass(1_000);
        assert.equal(await status.textContent(), "", "an answered send must not show it afterwards");

        // A slow one: the time counts from its own start.
        await isReady();
        const slow = await stepwiseSend("hello slow");
        try {
          await pass(250);
          assert.equal(await status.textContent(), "");
          await pass(100);
          await status.filter({ hasText: "Sending…" }).waitFor({ timeout: 5_000 });
        } finally {
          await slow.done();
        }
        await pass(100);
        await status.filter({ hasText: /^$/ }).waitFor({ state: "attached", timeout: 10_000 });
      } finally {
        await page.clock.resume();
      }
    });

    test("an open send counts as unsent when the box is emptied, until its answer says it arrived", async () => {
      await startSaved();
      await page.getByTestId("assistant-new-thread").click();
      await isReady();

      await heldSend("prompt", "will be refused", async () => {
        await input().fill("");
        assert.equal((await closeWindow()).proceed, false, "leaving would lose a message that can still be refused");
        await names(SENDING_LABEL);
        await page.getByTestId("dismiss-save-notice").click();
        await clickMenu("project.new");
        await names(SENDING_LABEL);
      }, (route) => route.fulfill(refusal("the agent is still working")), () =>
        sendError().filter({ hasText: "the agent is still working" }).waitFor({ timeout: 10_000 }));
      assert.equal(await input().inputValue(), "will be refused");

      // Not asked while it is open: a second question would go on by itself and prove nothing.
      await heldSend("prompt", "hello", () => input().fill(""), (route) => route.continue(), async () => {
        await entries(page, "agent").first().waitFor({ timeout: 30_000 });
        await isReady();
        // Send is enabled again only after the answer.
        await input().fill("probe");
        await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
        await input().fill("");
      });
      assert.equal((await closeWindow()).proceed, true, "it arrived, so nothing is asked");
    });

    test("a file picked after a project switch does not land in the next project's box (C2)", async () => {
      await startSaved();
      const [file] = await writeImages(path.join(env.work, `attach-${(count += 1)}`), 1, "ref");
      await page.evaluate(() => {
        const g = globalThis as unknown as WithDriver & { __pick: (paths: string[]) => void };
        g.__komaDirectorMockDriver.stubOpenDialog(new Promise((resolve) => (g.__pick = resolve)));
      });
      await page.getByTestId("assistant-attach").click();
      await projectSwitch(page, "untitled", () => clickMenu("project.new"));
      await shows(/^Untitled$/);
      await page.evaluate((f) => (globalThis as unknown as { __pick: (paths: string[]) => void }).__pick([f]), file!);
      await page.waitForTimeout(100);
      assert.equal(await page.getByTestId("assistant-chip").count(), 0, "late file pick must not land in the new project");
    });
  });
}
