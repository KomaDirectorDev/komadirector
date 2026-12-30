// The assistant dock right after a project switch, on a real core with the scripted agent. Two orders of
// answers went wrong, and both are forced here, so the tests do not depend on how loaded the machine is:
// - the settings, with the saved Plan, arrive after the first message: the dock sends Manual without knowing;
// - a read that the switch replaced runs on and ends before the read that counts.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page, Route } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectSwitch, projectWithCuts, saveOnFailure, startEnv, unrouteAndWait, watchProjectSwitch } from "./harness.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

/** The reads that belong to one project. `late` names the one whose replaced read overtakes the read that counts. */
type Late = "/assistant" | "/settings";

/** What the page's script of `forceOrder` offers the test. */
interface Order {
  arm(late: Late): void;
  /** True once the replaced read has read again and the other answers of the new project are in. */
  overtaken: boolean;
  /** What the new project's screen showed of the last one, in any frame since it is on screen. */
  wrong: string[];
  /** Lets the read that counts answer. */
  release(): void;
}

/**
 * Runs in the page before its scripts. Once armed: the project's answers wait until the core's events of the switch
 * have made the UI read `late` again, with the last project still on screen. When the new project is on screen, its
 * own read of `late` is held, and the replaced one is let go. Every frame then says what the screen shows.
 *
 * A gate that has opened stays open. The core sends the events of a switch before it answers the switch itself, so
 * the answer of `POST /project/untitled` can come after the other answers of its gate went on. Held then, it would
 * never go on, and the page's command would never finish (CI run 51703597176).
 */
function forceOrder(): void {
  const page = window as unknown as { __order: Order };
  const realFetch = window.fetch.bind(window);
  const realInfo = console.info.bind(console);
  let late: Late | null = null;
  let switched = false;
  let stoppedSeen = false;
  let readsAgain = false;
  /** Answers that wait until the gate opens. After that, answers pass. */
  interface Gate { open: boolean; waiting: (() => void)[] }
  const gate = (): Gate => ({ open: false, waiting: [] });
  const early = gate(); // `late` read before the switch: opens once the new project's own read is answered
  const counted = gate(); // the new project's own read of `late`: opens at `release`
  const others = gate(); // its other read: opens after the replaced read
  const project = gate(); // the project's answers: opens once the last project's read of `late` and the event are in
  const letGo = (held: Gate) => { held.open = true; for (const go of held.waiting.splice(0)) go(); };
  const letProjectGo = () => { if (stoppedSeen && early.waiting.length > 0) setTimeout(() => letGo(project), 0); };
  const watch = () => {
    if (document.querySelectorAll("[data-testid=assistant-entry]").length > 0) order.wrong.push("the last project's conversation");
    if (document.querySelector<HTMLSelectElement>("[data-testid=assistant-mode]")?.value === "auto") order.wrong.push("Auto");
    requestAnimationFrame(watch);
  };
  const order: Order = {
    arm: (path) => { late = path; },
    overtaken: false,
    wrong: [],
    release: () => { late = null; for (const held of [project, early, others, counted]) letGo(held); },
  };
  page.__order = order;
  console.info = (...args: unknown[]) => {
    realInfo(...args);
    const text = String(args[0]);
    if (late === null) return;
    if (text.startsWith("project: opening ")) {
      switched = true;
      requestAnimationFrame(() => requestAnimationFrame(watch)); // the new project is painted by then
    }
    if (switched && text === `${late.slice(1)}: the open project changed during a read; reading again`) readsAgain = true;
  };
  window.WebSocket = class extends window.WebSocket {
    constructor(url: string | URL, protocols?: string | string[]) {
      super(url, protocols);
      this.addEventListener("message", (message: MessageEvent) => {
        if (late === null || (JSON.parse(String(message.data)) as { type: string }).type !== "assistant.changed") return;
        stoppedSeen = true; // the core has sent the new project's empty view
        letProjectGo();
      });
    }
  };
  window.fetch = async (input, init) => {
    const request = new Request(input, init);
    const { pathname } = new URL(request.url);
    const held = async (by: Gate) => {
      const answer = await realFetch(request);
      if (by.open) return answer;
      await new Promise<void>((resolve) => {
        by.waiting.push(resolve);
        if (by === early || by === project) letProjectGo();
        if (by === counted) setTimeout(() => letGo(early), 0);
      });
      return answer;
    };
    if (late === null) return realFetch(request);
    if (pathname === "/project/untitled" || (pathname === "/project" && !switched)) return held(project);
    if (request.method !== "GET" || (pathname !== "/assistant" && pathname !== "/settings")) return realFetch(request);
    if (pathname !== late) return switched && !order.overtaken ? held(others) : realFetch(request);
    if (!switched) return held(early);
    if (!readsAgain) return held(counted);
    readsAgain = false;
    const answer = await realFetch(request);
    // The UI takes this answer first, then the others, which make the dock render again.
    setTimeout(() => { letGo(others); order.overtaken = true; }, 100);
    return answer;
  };
}

for (const name of browserNames) {
  describe(`assistant after a project switch (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `assistant after a project switch (${name})`));

    const entries = () => page.getByTestId("assistant-entry");
    const mode = () => page.getByTestId("assistant-mode").inputValue();
    const state = (value: string) => page.getByTestId("assistant-state").and(page.locator(`[data-state=${value}]`)).waitFor({ timeout: 60_000 });

    /** Opens a new project with one cut (no gap, so no job that New would ask about) and reloads the page on it. */
    async function openProject(): Promise<void> {
      await call(env.client.api.POST("/assistant/stop"));
      await projectWithCuts(env, 1);
      await page.reload();
      await page.getByTestId("cut-count").or(page.getByTestId("fill-workspace")).first().waitFor();
      await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor();
      await page.getByTestId("assistant-input").waitFor();
      // Wait for GET /settings to load the configured custom agent so Enter does not launch a default ACP agent.
      await page.waitForFunction(
        () => (document.querySelector<HTMLSelectElement>("[data-testid=assistant-agent-select]")?.value ?? "") === "prompt.acp-custom",
      );
    }

    /** Chooses a mode in the dock and waits until the core has stored it. */
    async function choose(next: "auto" | "plan"): Promise<void> {
      const stored = page.waitForResponse((r) => r.url().endsWith("/settings/values/assistant.mode") && r.request().method() === "PUT");
      await page.getByTestId("assistant-mode").selectOption(next);
      assert.equal((await stored).status(), 200);
    }

    const clickNew = () => page.getByRole("button", { name: "New…", exact: true }).click();

    before(async () => {
      env = await startEnv();
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "assistant.agent" } }, body: "prompt.acp-custom" as never }));
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "ui.assistant.open" } }, body: true as never }));
      await projectWithCuts(env, 1);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.addInitScript(forceOrder);
    });

    after(async () => {
      if (env) await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      await browser?.close();
      await env?.close();
    });

    for (const late of ["/assistant", "/settings"] as const) {
      test(`the new project never shows the last one's conversation or Auto when a replaced read of ${late} ends first`, async () => {
        await openProject();
        await page.getByTestId("assistant-input").fill("hello");
        await page.getByTestId("assistant-input").press("Enter");
        await entries().and(page.locator("[data-kind=agent]")).first().waitFor({ timeout: 60_000 });
        await state("ready");
        await choose("auto");
        await call(env.client.api.POST("/assistant/stop"));
        await state("stopped");
        assert.deepEqual([await entries().count() > 0, await mode()], [true, "auto"], "the first project's dock");

        await page.evaluate((path) => (window as unknown as { __order: Order }).__order.arm(path), late);
        const finished = watchProjectSwitch(page, "untitled", 60_000);
        await clickNew();
        await page.waitForFunction(() => (window as unknown as { __order: Order }).__order.overtaken, undefined, { timeout: 30_000 });
        await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
        await page.evaluate(async () => {
          for (let i = 0; i < 20; i++) await new Promise((resolve) => requestAnimationFrame(resolve));
        });
        const wrong = await page.evaluate(() => [...new Set((window as unknown as { __order: Order }).__order.wrong)]);
        await page.evaluate(() => (window as unknown as { __order: Order }).__order.release());
        await finished();
        assert.deepEqual(wrong, []);
        // Then its own: an empty conversation in Manual.
        await page.getByTestId("assistant-input").waitFor({ timeout: 10_000 });
        assert.deepEqual([await entries().count(), await mode()], [0, "manual"]);
      });
    }

    test("a saved Plan holds in the new project when the first message goes out before the settings arrive", async () => {
      await openProject();
      await choose("plan");
      const held: Route[] = [];
      let holding = true;
      await page.route(/\/settings$/, async (route) => {
        if (holding && route.request().method() === "GET") held.push(route);
        else await route.continue();
      });
      try {
        await projectSwitch(page, "untitled", clickNew, 60_000);
        await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
        assert.equal(await mode(), "manual", "the dock does not know the saved mode yet");
        const start = page.waitForRequest((r) => r.url().endsWith("/assistant/start"));
        await page.getByTestId("assistant-input").fill("mode");
        await page.getByTestId("assistant-input").press("Enter");
        assert.equal((JSON.parse((await start).postData() ?? "{}") as { mode?: string }).mode, "manual", "so it sends Manual");
        const reply = entries().and(page.locator("[data-kind=agent]")).first();
        await reply.waitFor({ timeout: 60_000 });
        await state("ready");
        assert.equal(await reply.textContent(), "mode: plan");
        assert.equal(await mode(), "plan", "the dock shows the mode in force");
      } finally {
        holding = false;
        await Promise.all(held.map((route) => route.continue().catch(() => undefined))); // a superseded GET /settings may already be aborted
        await unrouteAndWait(page);
      }
      // A Manual the user chooses is another matter: it applies.
      const taken = page.waitForResponse((r) => r.url().endsWith("/settings/values/assistant.mode") && r.request().method() === "PUT");
      await page.getByTestId("assistant-mode").selectOption("manual");
      assert.equal((await taken).status(), 200);
      assert.equal((await call(env.client.api.GET("/assistant"))).mode, "manual");
    });
  });
}
