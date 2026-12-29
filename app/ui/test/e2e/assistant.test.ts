// Assistant dock across Chromium and WebKit: pick the agent configured in Settings (the custom
// command, here the core's scripted test agent core/tests/fake_acp_agent.py) and start it with the first
// message, keep the dock open beside Jobs and remember its width, chat with streamed replies, follow the
// agent's UI commands (workspace, gap, compare mode), tool calls as collapsed rows, approve and deny a
// project change, Always allow, the agent's plan, the agent's model and effort, permission modes (Plan,
// then run the plan as Manual), thread history (read, continue, delete), import_cuts with approval and "Add these as cuts", auto-scroll that stops when the user scrolls up, cancel
// a turn, stop the agent and start a new thread.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page, Request } from "playwright-core";
import { BROWSERS, type Env, browserNames, cutOrder, openUi, saveOnFailure, projectWithCuts, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type MockDriver = { stubOpenDialog(paths: string[]): void; dropFiles(paths: string[]): void };

const coreDir = path.resolve(import.meta.dirname, "../../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

async function send(page: Page, text: string): Promise<void> {
  await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
  await page.getByTestId("assistant-input").and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
  await page.getByTestId("assistant-input").fill(text);
  await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
  await page.getByTestId("assistant-input").press("Enter");
}

async function idle(page: Page): Promise<void> {
  await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 60_000 });
}

/** Sends a message and waits for the agent's reply and the end of the turn (`idle` alone can pass before it starts). */
async function turn(page: Page, text: string): Promise<void> {
  const replies = await entries(page, "agent").count();
  await send(page, text);
  await entries(page, "agent").nth(replies).waitFor({ timeout: 60_000 });
  await idle(page);
}

/** Stops the agent and waits until its thread has ended. */
async function stopAgent(page: Page): Promise<void> {
  await page.getByTestId("assistant-menu").click();
  await page.getByTestId("assistant-stop").click();
  await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 30_000 });
}

/** Opens History and picks the thread `id`, which must be listed. */
async function pickThread(page: Page, id: string): Promise<void> {
  await page.getByTestId("assistant-history").click();
  await page.locator(`[data-testid=assistant-history-item][data-thread-id="${id}"]`).click({ timeout: 15_000 });
  await page.getByTestId("assistant-past").waitFor();
}

for (const name of browserNames) {
  describe(`assistant panel (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `assistant panel (${name})`));
    let ids: string[];

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 3);
      ids = await cutOrder(env);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("fill-workspace").waitFor();
    });

    after(async () => {
      await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      await browser?.close();
      await env?.close();
    });

    test("starts the agent chosen from Settings' list with the first message", async () => {
      // The custom agent of Settings › Agents; the dock reads the list when it opens.
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
      await page.getByTestId("assistant-indicator").click();
      await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
      assert.equal(await page.getByTestId("assistant-title").textContent(), "New thread");
      await page.getByTestId("assistant-input").fill("hello");
      await page.getByTestId("assistant-input").press("Enter");
      await page.getByTestId("assistant-agent").filter({ hasText: "Fake agent 0.0.1" }).waitFor({ timeout: 30_000 });
      await entries(page, "agent").first().waitFor({ timeout: 30_000 });
      await idle(page);
      assert.equal(await entries(page, "user").last().textContent(), "hello");
      assert.equal(await entries(page, "agent").last().textContent(), "Hello");
      assert.equal(await page.getByTestId("assistant-title").textContent(), "hello");
      const settings = await call(env.client.api.GET("/settings"));
      assert.equal(settings.values["assistant.agent"], "prompt.acp-custom");
      assert.equal(settings.values["ui.assistant.open"], true);
    });

    test("stays open beside Jobs and remembers its width", async () => {
      await page.getByTestId("jobs-indicator").click();
      assert.equal(await page.getByTestId("assistant-dock").isVisible(), true, "opening Jobs keeps the assistant open");
      await page.getByTestId("jobs-indicator").click();
      const before = Number(await page.getByTestId("assistant-dock-resize").getAttribute("aria-valuenow"));
      await page.getByTestId("assistant-dock-resize").press("ArrowLeft");
      await page.getByTestId("assistant-dock-resize").and(page.locator(`[aria-valuenow="${before + 16}"]`)).waitFor();
      for (let i = 0; i < 50; i++) {
        if ((await call(env.client.api.GET("/settings"))).values["ui.assistant.width"] === before + 16) break;
        await page.waitForTimeout(100);
      }
      assert.equal((await call(env.client.api.GET("/settings"))).values["ui.assistant.width"], before + 16);
      assert.equal(Math.round((await page.getByTestId("assistant-dock").boundingBox())!.width), before + 16);
    });

    test("follows the agent's UI commands", async () => {
      await send(page, `tool select_gap {"after": "${ids[1]}", "before": "${ids[2]}"}`);
      await page.getByTestId("active-gap-title").filter({ hasText: "img002.png → img003.png" }).waitFor({ timeout: 30_000 });
      await idle(page);
      await send(page, 'tool set_compare_mode {"mode": "onion"}');
      await page.getByTestId("compare-onion").and(page.locator("[aria-pressed=true]")).waitFor({ timeout: 30_000 });
      await idle(page);
      await send(page, 'tool show_workspace {"workspace": "arrange"}');
      await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor({ timeout: 30_000 });
      await idle(page);
      assert.equal(await entries(page, "tool").last().getAttribute("data-status"), "completed");
      // Tool calls are collapsed one-line rows without the server suffix; a click shows arguments and result.
      const row = entries(page, "tool").last();
      assert.equal(await row.locator("summary").textContent(), "✓show_workspace");
      assert.equal(await row.locator("details").evaluate((d: HTMLDetailsElement) => d.open), false);
      await row.locator("summary").click();
      await row.locator("pre").filter({ hasText: "showing arrange" }).waitFor();
    });

    test("asks before changing the project: deny keeps it, allow applies it", async () => {
      const reversed = [...ids].reverse();
      const command = `tool reorder_cuts ${JSON.stringify({ order: reversed })}`;

      await send(page, command);
      await page.getByTestId("assistant-pill").filter({ hasText: "needs you" }).waitFor({ timeout: 30_000 });
      await page.getByTestId("approval-deny").click();
      await idle(page);
      assert.deepEqual(await cutOrder(env), ids);
      assert.match((await entries(page, "agent").last().textContent()) ?? "", /denied/);

      await send(page, command);
      await page.getByTestId("approval-allow").click({ timeout: 30_000 });
      await idle(page);
      assert.deepEqual(await cutOrder(env), reversed);
      const statuses = await entries(page, "approval").evaluateAll((els) => els.map((e) => e.getAttribute("data-status")));
      assert.deepEqual(statuses, ["denied", "allowed"]);
    });

    test("a draft's card says that the negative prompt can change, outside the agent's arguments", async () => {
      const order = await cutOrder(env);
      const jobs = (await call(env.client.api.GET("/jobs"))).jobs.length;
      await send(page, `tool draft_gap_prompt ${JSON.stringify({ after: order[0], before: order[1], plugin_id: "prompt.fake-template" })}`);
      const card = page.getByTestId("assistant-entry").and(page.locator("[data-kind=approval][data-status=pending]"));
      await card.waitFor({ timeout: 30_000 });
      assert.match((await card.getByTestId("approval-writes").textContent()) ?? "", /negative prompt/);
      await page.getByTestId("approval-deny").click();
      await idle(page);
      assert.equal((await call(env.client.api.GET("/jobs"))).jobs.length, jobs, "a denied draft starts no job");
    });

    test("a generation's card shows the saved negative prompt, and the job gets it", async () => {
      const [after, before] = (await cutOrder(env)) as [string, string];
      const path = { after, before };
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", { params: { path }, body: { text: "rain", negative: "blurry, extra fingers" } }));
      const jobs = (await call(env.client.api.GET("/jobs"))).jobs.map((job) => job.id);
      await send(page, `tool generate_candidates ${JSON.stringify({ after, before, plugin_id: "generate.fake-blend", count: 1 })}`);
      const card = page.getByTestId("assistant-entry").and(page.locator("[data-kind=approval][data-status=pending]"));
      await card.waitFor({ timeout: 30_000 });
      await card.locator("pre").filter({ hasText: '"negative_prompt": "blurry, extra fingers"' }).waitFor({ timeout: 10_000 });
      await page.getByTestId("approval-allow").click();
      await idle(page);
      const made = (await call(env.client.api.GET("/jobs"))).jobs.filter((job) => !jobs.includes(job.id));
      assert.equal(made.length, 1);
      const run = await call(env.client.api.GET("/runs/{run_id}", { params: { path: { run_id: made[0]!.id } } }));
      assert.equal(run.input["negative_prompt"], "blurry, extra fingers");
    });

    test("a generation's card shows the saved intent and ends when the prompt was changed meanwhile", async () => {
      const [after, before] = (await cutOrder(env)) as [string, string];
      const params = { path: { after, before } };
      const intent = { description: "she turns", steps: [], camera: "", keep: [], avoid: [] };
      await call(env.client.api.PUT("/gaps/{after}/{before}/intent", { params, body: { intent } }));
      const jobs = (await call(env.client.api.GET("/jobs"))).jobs.length;
      await send(page, `tool generate_candidates ${JSON.stringify({ after, before, plugin_id: "generate.fake-blend", count: 1 })}`);
      const card = page.getByTestId("assistant-entry").and(page.locator("[data-kind=approval][data-status=pending]"));
      await card.waitFor({ timeout: 30_000 });
      await card.locator("pre").filter({ hasText: '"description": "she turns"' }).waitFor({ timeout: 10_000 });
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", { params, body: { text: "typed while the card waited" } }));
      await page.getByTestId("approval-allow").click();
      await page.getByText("Not run (the project changed)").last().waitFor({ timeout: 30_000 });
      await idle(page);
      assert.equal((await call(env.client.api.GET("/jobs"))).jobs.length, jobs, "a card that is out of date starts no job");
      await call(env.client.api.PUT("/gaps/{after}/{before}/intent", { params, body: { intent: { ...intent, description: "" } } }));
    });

    test("Always allow lets the same app tool through for the rest of the thread", async () => {
      const prompt = (after: string, before: string, text: string) =>
        `tool set_gap_prompt ${JSON.stringify({ after, before, text })}`;
      await send(page, prompt(ids[0]!, ids[1]!, "rain"));
      await page.getByTestId("approval-always").click({ timeout: 30_000 });
      await idle(page);
      await turn(page, prompt(ids[1]!, ids[2]!, "snow"));
      assert.equal(await entries(page, "agent").last().textContent(), "result: saved");
      const statuses = await entries(page, "approval").evaluateAll((els) => els.map((e) => e.getAttribute("data-status")));
      assert.deepEqual(statuses.slice(-2), ["always", "auto"]);
      assert.match((await entries(page, "approval").last().textContent()) ?? "", /set_gap_prompt.*Auto-approved/);
    });

    test("shows the agent's plan collapsed, replaced by its updates", async () => {
      await turn(page, "plan");
      assert.equal(await entries(page, "plan").count(), 1);
      const plan = entries(page, "plan");
      assert.match((await plan.locator("summary").textContent()) ?? "", /Plan.*1\/2 done/);
      assert.equal(await plan.locator("details").evaluate((d: HTMLDetailsElement) => d.open), false);
    });

    test("offers the agent's model and effort, and the permission modes the core enforces", async () => {
      // Only what the agent offers (the scripted agent offers a model and an effort, plus a mode of its own).
      const options = page.getByTestId("assistant-option");
      await options.nth(1).waitFor();
      assert.deepEqual(await options.evaluateAll((els) => els.map((e) => e.getAttribute("data-category"))), ["model", "thought_level"]);
      await options.and(page.locator("[data-category=thought_level]")).selectOption("high");
      const effort = async () => (await call(env.client.api.GET("/assistant"))).agentOptions.find((o) => o.id === "effort")?.currentValue;
      for (let i = 0; i < 50 && (await effort()) !== "high"; i++) await page.waitForTimeout(100);
      assert.equal(await effort(), "high");
      await turn(page, "options");
      assert.equal(await entries(page, "agent").last().textContent(), "options: model=fast-model effort=high");

      // Plan: changes are refused by the core, then the user runs the plan as Manual.
      await page.getByTestId("assistant-mode").selectOption("plan");
      for (let i = 0; i < 50 && (await call(env.client.api.GET("/assistant"))).mode !== "plan"; i++) await page.waitForTimeout(100);
      const order = await cutOrder(env);
      await turn(page, `tool reorder_cuts ${JSON.stringify({ order: [...order].reverse() })}`);
      assert.match((await entries(page, "agent").last().textContent()) ?? "", /Plan mode/);
      assert.deepEqual(await cutOrder(env), order);
      assert.equal(await entries(page, "approval").last().getAttribute("data-status"), "refused");
      await page.getByTestId("assistant-run-plan").and(page.locator("[data-mode=manual]")).click();
      await entries(page, "user").filter({ hasText: "Go ahead with the plan." }).waitFor({ timeout: 30_000 });
      await idle(page);
      assert.equal(await page.getByTestId("assistant-mode").inputValue(), "manual");
      assert.equal((await call(env.client.api.GET("/assistant"))).mode, "manual");
      assert.equal((await call(env.client.api.GET("/settings"))).values["assistant.mode"], "manual");
      assert.equal(await page.getByTestId("assistant-plan-run").count(), 0);
    });

    test("follows new entries until the user scrolls up", async () => {
      const size = page.viewportSize()!;
      await page.setViewportSize({ width: size.width, height: 420 });
      try {
        const log = page.getByTestId("assistant-log");
        await log.evaluate((el) => { el.scrollTop = el.scrollHeight; el.dispatchEvent(new Event("scroll")); });
        await turn(page, "hello");
        assert.ok(await log.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight <= 24), "at the bottom, it follows");
        assert.equal(await page.getByTestId("assistant-jump").count(), 0);

        await log.evaluate((el) => { el.scrollTop = 0; el.dispatchEvent(new Event("scroll")); });
        await page.getByTestId("assistant-jump").waitFor();
        await turn(page, "hello");
        assert.equal(await log.evaluate((el) => el.scrollTop), 0, "scrolled up, it stays");
        await page.getByTestId("assistant-jump").click();
        assert.ok(await log.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight <= 24));
        await page.getByTestId("assistant-jump").waitFor({ state: "detached" });
      } finally {
        await page.setViewportSize(size);
      }
    });

    test("attaches images picked or dropped on the dock, and a dropped folder as a path", async () => {
      const [picked, dropped] = await writeImages(path.join(env.work, `attach-${name}`), 2, "ref");
      const folder = path.join(env.work, `attach-${name}`);
      await page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: MockDriver }).__komaDirectorMockDriver.stubOpenDialog([p]), picked!);
      await page.getByTestId("assistant-attach").click();
      // A drop on the dock attaches; anywhere else it would import the images as cuts.
      await page.getByTestId("assistant-dock").dispatchEvent("drop");
      await page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: MockDriver }).__komaDirectorMockDriver.dropFiles(p), [dropped!, folder]);
      await page.getByTestId("assistant-chip").nth(2).waitFor();
      const chips = page.getByTestId("assistant-chip");
      assert.deepEqual(await chips.evaluateAll((els) => els.map((e) => e.getAttribute("data-kind"))), ["image", "image", "file"]);
      assert.deepEqual(await chips.allTextContents(), ["🖼ref001.png✕", "🖼ref002.png✕", `📁attach-${name}✕`]);

      await turn(page, "images");
      assert.equal(await entries(page, "agent").last().textContent(), "images: 2 image/png image/png");
      const user = entries(page, "user").last();
      assert.match((await user.textContent()) ?? "", /📎 ref001\.png {2}📎 ref002\.png/);
      assert.deepEqual(await user.getByTestId("assistant-entry-mentions").locator(".chip").allTextContents(), [`attach-${name}`]);
      await page.getByTestId("assistant-chips").waitFor({ state: "detached", timeout: 10_000 });
      assert.equal(await chips.count(), 0);
      assert.deepEqual(await cutOrder(env), [...ids].reverse()); // nothing was imported
    });

    test("@-mentions a gap and takes a cut dragged from the strip as chips the agent reads with ids", async () => {
      await page.getByTestId("workspace-fill").click();
      const input = page.getByTestId("assistant-input");
      await input.fill("look at @img003");
      await page.getByTestId("mention-option").first().waitFor();
      const options = await page.getByTestId("mention-option").allTextContents();
      assert.ok(options[0]!.includes("img003.png"), options.join(" | "));
      // Down to the first gap with img003 in it, then Enter picks it and removes the @word.
      const gapIndex = options.findIndex((o) => o.includes("→"));
      for (let i = 0; i < gapIndex; i++) await input.press("ArrowDown");
      await input.press("Enter");
      await page.getByTestId("mention-menu").waitFor({ state: "detached" });
      assert.equal(await input.inputValue(), "look at ");

      // A cut dragged from the cut strip (only its id travels).
      const cut = page.locator(`[data-testid=strip-cut][data-cut-id="${ids[0]}"]`);
      const transfer = await page.evaluateHandle(() => new DataTransfer());
      await cut.dispatchEvent("dragstart", { dataTransfer: transfer });
      await page.getByTestId("assistant-editor").dispatchEvent("dragover", { dataTransfer: transfer });
      await page.getByTestId("assistant-editor").dispatchEvent("drop", { dataTransfer: transfer });
      await page.getByTestId("assistant-chip").nth(1).waitFor();
      assert.deepEqual(await page.getByTestId("assistant-chip").evaluateAll((els) => els.map((e) => e.getAttribute("data-kind"))), ["gap", "cut"]);

      await input.fill("context");
      const replies = await entries(page, "agent").count();
      await input.press("Enter");
      await entries(page, "agent").nth(replies).waitFor({ timeout: 30_000 });
      await idle(page);
      const reply = (await entries(page, "agent").last().textContent()) ?? "";
      assert.match(reply, /gap between cut "img00\d\.png" and cut "img00\d\.png" \(after: \S+, before: \S+\)/);
      assert.match(reply, new RegExp(`cut "img00\\d\\.png" \\(cut id: ${ids[0]}\\)`));
      assert.equal(await entries(page, "user").last().getByTestId("assistant-entry-mentions").locator(".chip").count(), 2);
    });

    test("imports cuts: import_cuts asks with every path, Add these as cuts needs no approval", async () => {
      const folder = path.join(env.work, `import-${name}`);
      await writeImages(folder, 2, "scan");
      const start = await cutOrder(env);
      const approvals = await entries(page, "approval").count();

      await send(page, `tool import_cuts ${JSON.stringify({ folder, index: 0 })}`);
      const card = page.getByTestId("assistant-entry").and(page.locator("[data-kind=approval][data-status=pending]"));
      await card.waitFor({ timeout: 30_000 });
      const shown = JSON.parse((await card.locator("pre").textContent()) ?? "{}") as { images: string[] };
      assert.deepEqual(shown.images, ["scan001.png", "scan002.png"]);
      assert.deepEqual(await cutOrder(env), start, "nothing changes before the user allows it");
      await page.getByTestId("approval-allow").click();
      await idle(page);
      const imported = await cutOrder(env);
      assert.equal(imported.length, start.length + 2);
      assert.deepEqual(imported.slice(2), start);
      const records = (await call(env.client.api.GET("/assistant/records"))).records;
      assert.equal(records.at(-1)?.tool, "import_cuts");
      assert.deepEqual(records.at(-1)?.cuts, imported.slice(0, 2));

      // The images attached to an earlier message: the user's own import, after the last cut, no approval.
      const attached = entries(page, "user").filter({ hasText: "📎 ref001.png" });
      await attached.getByTestId("assistant-add-cuts").click();
      await attached.getByTestId("assistant-add-cuts").filter({ hasText: "Added 2 cuts" }).waitFor({ timeout: 30_000 });
      const added = await cutOrder(env);
      assert.equal(added.length, imported.length + 2);
      assert.deepEqual(added.slice(0, imported.length), imported);
      assert.equal(await entries(page, "approval").count(), approvals + 1);
    });

    test("stops a turn, stops the agent from the menu, and starts a new thread", async () => {
      await send(page, "wait");
      await page.getByTestId("assistant-cancel").click({ timeout: 30_000 });
      await idle(page);
      await entries(page, "notice").filter({ hasText: "cancelled" }).waitFor();
      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-stop").click();
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 30_000 });
      assert.equal((await call(env.client.api.GET("/assistant"))).state, "stopped");

      await page.getByTestId("assistant-new-thread").click();
      await idle(page);
      assert.equal(await page.getByTestId("assistant-entry").count(), 0);
      assert.equal(await page.getByTestId("assistant-title").textContent(), "New thread");
      assert.equal(await page.getByTestId("assistant-stopping").count(), 0);
      assert.equal(await page.getByTestId("assistant-new-thread").isDisabled(), true);
    });

    test("keeps past threads of the project: read one, continue it, delete another", async () => {
      await turn(page, "session");
      await page.getByTestId("assistant-usage").filter({ hasText: "/ 200k" }).waitFor({ timeout: 30_000 });
      const current = (await call(env.client.api.GET("/assistant"))).threadId;

      await page.getByTestId("assistant-history").click();
      const items = page.getByTestId("assistant-history-item");
      await items.nth(1).waitFor();
      assert.equal(await items.first().getAttribute("data-thread-id"), current);
      assert.equal(await items.first().getAttribute("aria-current"), "true");
      const first = items.filter({ hasText: /^hello/ });
      const firstId = await first.getAttribute("data-thread-id");
      await first.click();
      await page.getByTestId("assistant-past").waitFor();
      await page.getByTestId("assistant-title").filter({ hasText: /^hello$/ }).waitFor();
      await entries(page, "user").first().waitFor();
      assert.equal(await entries(page, "user").first().textContent(), "hello");
      assert.equal(await page.getByTestId("assistant-input").count(), 0, "a past thread is read, not written");
      assert.equal(await page.getByTestId("assistant-history-continue").isDisabled(), true);
      await page.getByTestId("assistant-history-back").click();
      await page.getByTestId("assistant-title").filter({ hasText: /^session$/ }).waitFor();

      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-stop").click();
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 30_000 });
      // Continue the first thread: its transcript comes back and the conversation goes on.
      await page.getByTestId("assistant-history").click();
      await items.and(page.locator(`[data-thread-id="${firstId}"]`)).click();
      await page.getByTestId("assistant-history-continue").click({ timeout: 30_000 });
      for (let i = 0; i < 100 && (await call(env.client.api.GET("/assistant"))).threadId !== firstId; i++) await page.waitForTimeout(100);
      await idle(page);
      assert.equal((await call(env.client.api.GET("/assistant"))).threadId, firstId);
      assert.equal(await page.getByTestId("assistant-title").textContent(), "hello");
      const before = await entries(page, "user").count();
      assert.ok(before > 1);
      await turn(page, "hello");
      assert.equal(await entries(page, "user").count(), before + 1);

      // Delete the other one.
      await page.getByTestId("assistant-history").click();
      await items.and(page.locator(`[data-thread-id="${current}"]`)).click();
      await page.getByTestId("assistant-history-delete").click();
      await page.getByTestId("assistant-past").waitFor({ state: "detached" });
      const left = (await call(env.client.api.GET("/assistant/threads"))).threads.map((t) => t.id);
      assert.deepEqual(left, [firstId]);
    });

    test("continues the current thread from History after Stop, never while an agent runs", async () => {
      const input = page.getByTestId("assistant-input");
      const past = page.getByTestId("assistant-past");
      const status = async () => call(env.client.api.GET("/assistant"));
      const pickCurrent = async (): Promise<void> => {
        await page.getByTestId("assistant-history").click();
        await page.locator("[data-testid=assistant-history-item][aria-current=true]").click();
        await page.getByTestId("assistant-history-list").waitFor({ state: "detached" });
      };
      await turn(page, "session");
      const session = await entries(page, "agent").last().textContent();
      const running = await status();
      const shown = await page.getByTestId("assistant-entry").count();

      // While the agent runs a click changes nothing: the live view, its text and the agent stay.
      await input.fill("not sent yet");
      await pickCurrent();
      assert.equal(await past.count(), 0);
      assert.equal(await input.inputValue(), "not sent yet");
      assert.equal((await status()).threadInstance, running.threadInstance);

      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-stop").click();
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 30_000 });
      await pickCurrent();
      await past.waitFor();
      assert.equal(await page.getByTestId("assistant-entry").count(), shown);
      assert.equal(await page.getByTestId("assistant-history-delete").count(), 0);
      await page.getByTestId("assistant-history-back").click();
      await past.waitFor({ state: "detached" });
      assert.equal(await input.inputValue(), "not sent yet");

      // Continue: the same thread and session, the chosen mode, and the text still in the box.
      await page.getByTestId("assistant-mode").selectOption("plan");
      await pickCurrent();
      await page.locator("[data-testid=assistant-history-continue]:enabled").click();
      await idle(page);
      assert.equal(await past.count(), 0);
      assert.equal(await input.inputValue(), "not sent yet");
      const continued = await status();
      assert.equal(continued.threadId, running.threadId);
      assert.equal(continued.mode, "plan");
      await input.fill("");
      await turn(page, "session");
      assert.equal(await entries(page, "agent").last().textContent(), session);

      // The bar goes away when an agent starts in the thread from elsewhere.
      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-stop").click();
      await page.getByTestId("assistant-state").and(page.locator("[data-state=stopped]")).waitFor({ timeout: 30_000 });
      await pickCurrent();
      await past.waitFor();
      await call(env.client.api.POST("/assistant/start", { body: { command: JSON.parse(agentCommand) as string[], resume: running.threadId! } }));
      await past.waitFor({ state: "detached", timeout: 30_000 });
      await idle(page);
      await page.getByTestId("assistant-mode").selectOption("manual");
    });

    test("the next message after Stop continues the conversation on screen; a refused start changes nothing", async () => {
      const status = async () => call(env.client.api.GET("/assistant"));
      const input = page.getByTestId("assistant-input");
      await turn(page, "session");
      const session = await entries(page, "agent").last().textContent();
      const { threadId } = await status();
      const shown = await page.getByTestId("assistant-entry").allTextContents();
      await stopAgent(page);

      // An edited agent command does not remember the conversation: the dock says so, and nothing with the old one.
      const forgets = page.getByTestId("assistant-forgets");
      assert.equal(await forgets.count(), 0);
      const command = JSON.parse(agentCommand) as string[];
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: JSON.stringify([command[0], "-X", "utf8", ...command.slice(1)]) } }));
      await forgets.filter({ hasText: "does not remember this conversation" }).waitFor({ timeout: 10_000 });
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
      await forgets.waitFor({ state: "detached", timeout: 10_000 });

      // The core refuses the start: the message and its chip are back, and the conversation is still there.
      await input.and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
      await input.fill("session @img003");
      await page.getByTestId("mention-option").first().click();
      await page.route("**/assistant/start", (route) => route.fulfill({
        status: 409,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "AssistantError", message: "start refused" } }),
      }));
      await page.locator("[data-testid=assistant-send]:enabled").click();
      await page.getByTestId("assistant-send-error").filter({ hasText: "start refused" }).waitFor({ timeout: 10_000 });
      await unrouteAndWait(page);
      assert.match(await input.inputValue(), /^session/);
      assert.equal(await page.getByTestId("assistant-chip").count(), 1);
      assert.deepEqual(await page.getByTestId("assistant-entry").allTextContents(), shown);

      // Sent again: the same conversation and session, the old text above it, the message there once.
      const users = await entries(page, "user").count();
      const replies = await entries(page, "agent").count();
      await page.locator("[data-testid=assistant-send]:enabled").click();
      await entries(page, "agent").nth(replies).waitFor({ timeout: 60_000 });
      await idle(page);
      assert.equal(await entries(page, "agent").last().textContent(), session);
      assert.equal((await status()).threadId, threadId);
      assert.deepEqual((await page.getByTestId("assistant-entry").allTextContents()).slice(0, shown.length), shown);
      assert.equal(await entries(page, "user").count(), users + 1);
      assert.equal(await entries(page, "user").last().getByTestId("assistant-entry-mentions").locator(".chip").count(), 1);
    });

    test("lists a thread that began after History was last shown, with one read each time", async () => {
      let reads = 0;
      const count = (request: Request): void => {
        if (request.method() === "GET" && new URL(request.url()).pathname === "/assistant/threads") reads += 1;
      };
      await stopAgent(page);
      page.on("request", count);
      const history = page.getByTestId("assistant-history");
      const items = page.getByTestId("assistant-history-item");
      await history.click();
      await items.first().waitFor();
      const listed = await items.count();
      await history.click();
      await items.first().waitFor({ state: "detached" });

      await page.getByTestId("assistant-new-thread").click();
      await idle(page);
      await turn(page, "hello");
      await stopAgent(page);
      const current = (await call(env.client.api.GET("/assistant"))).threadId!;
      await pickThread(page, current);
      await page.locator("[data-testid=assistant-history-continue]:enabled").waitFor();
      await page.getByTestId("assistant-history-back").click();

      await history.click();
      await items.nth(listed).waitFor();
      await history.click();
      await items.first().waitFor({ state: "detached" });
      page.off("request", count);
      assert.equal(reads, 3, "one read each time History is shown");
    });

    test("shows a past thread as it is now after it was read, continued and left", async () => {
      const past = (await call(env.client.api.GET("/assistant"))).threadId!;
      const newThread = async (): Promise<void> => {
        await page.getByTestId("assistant-new-thread").click();
        await idle(page);
      };
      await newThread();
      await pickThread(page, past);
      await entries(page, "user").first().waitFor();
      const before = await entries(page, "user").count();
      await page.getByTestId("assistant-history-back").click();
      await stopAgent(page);

      await pickThread(page, past);
      await page.locator("[data-testid=assistant-history-continue]:enabled").click();
      await idle(page);
      await turn(page, "session");
      await stopAgent(page);
      await newThread();
      await pickThread(page, past);
      await entries(page, "user").nth(before).waitFor({ timeout: 15_000 });
      assert.equal(await entries(page, "user").count(), before + 1);
      assert.equal(await entries(page, "user").last().textContent(), "session");
      await page.getByTestId("assistant-history-back").click();
    });

    test("closes from its menu and from Mod+Shift+A", async () => {
      await page.getByTestId("assistant-menu").click();
      await page.getByTestId("assistant-close").click();
      await page.getByTestId("assistant-dock").waitFor({ state: "detached" });
      await page.keyboard.press("Control+Shift+A");
      await page.getByTestId("assistant-dock").waitFor();
      assert.equal(await page.getByTestId("assistant-indicator").getAttribute("aria-pressed"), "true");
    });
  });
}
