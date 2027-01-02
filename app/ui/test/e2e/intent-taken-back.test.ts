// An intent field that is changed and not saved when the user clicks Generate, Evaluate or a batch, and that the user
// takes back while the action waits for the check of its settings or for the save of the prompt. The action still saves
// the text of the click, so the field is an unapplied change until that is over: leaving Fill names it. An action that
// ends without a save leaves nothing behind. In Chromium and WebKit with the mock shell.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, beforeEach, describe, test } from "node:test";
import type { Browser, Page, Request, Route } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleShownGap, startEnv, unrouteAndWait } from "./harness.ts";

const LIMIT = { timeout: 90_000 };
const NOT_APPLIED = "Not applied yet, so not saved: the intent (Save intent)";
/** What the action waits for, and where that request goes. */
const WAITS = { "settings check": "**/validate", "save of the prompt": "**/gaps/*/*/prompt" } as const;
type Wait = keyof typeof WAITS;
type Action = "generate" | "evaluate" | "batch";
const ACTIONS: readonly Action[] = ["generate", "evaluate", "batch"];

for (const name of browserNames) {
  describe(`An intent taken back while an action waits (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    /** The intent saves that the page sent in this test. */
    let puts = 0;
    before(async () => {
      env = await startEnv();
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      page.on("request", (request: Request) => void (puts += request.method() === "PUT" && request.url().endsWith("/intent") ? 1 : 0));
    });
    beforeEach(() => void (puts = 0));
    afterEach(saveOnFailure(() => page, `intent-taken-back (${name})`));
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const camera = () => page.getByTestId("intent-card").getByLabel("Camera", { exact: true });
    const saveIntent = () => page.getByRole("button", { name: "Save intent" });
    const prompt = () => page.getByTestId("gap-prompt");
    const gaps = () => page.getByTestId("gap-select");
    const arrange = () => page.getByTestId("workspace-arrange").click();
    const error = () => page.getByTestId("inspector-error");
    const notice = (text: string) => page.locator("[data-testid=save-notice]").filter({ hasText: text });
    /** Shows the intent, or the prompt and the settings (Advanced). */
    const show = async (what: "intent" | "advanced") => {
      const card = page.getByTestId("intent-card");
      if ((await card.isVisible()) !== (what === "intent")) await page.getByTestId("fill-advanced-toggle").click();
      await (what === "intent" ? card : prompt()).waitFor();
    };
    /** The cameras saved in the project. */
    const saved = async () => (await call(env.client.api.GET("/project"))).project.gaps.flatMap((gap) => gap.intent?.camera || []);
    const savedIs = async (cameras: string[], why: string) => {
      for (let i = 0; i < 200 && JSON.stringify(await saved()) !== JSON.stringify(cameras); i += 1) await page.waitForTimeout(50);
      assert.deepEqual(await saved(), cameras, why);
    };
    /** Whether Arrange was shown, or Fill stayed and said why. */
    const leftOrStopped = async () => {
      const [left, stopped] = [page.getByTestId("cut-count"), page.locator("[data-testid=save-notice][data-kind=failed]")];
      await left.or(stopped).first().waitFor({ timeout: 10_000 });
      return (await stopped.count()) > 0 ? "stopped" : "left";
    };
    /**
     * Waits until the page has finished its inspector requests and Save intent is disabled for having nothing unsaved.
     * Save intent is also disabled while a request is pending, so checking it alone can pass before the page handles the answer.
     */
    const intentSettled = async (timeout = 10_000) => {
      await page.getByTestId("generate-btn").and(page.locator(":enabled")).waitFor({ timeout });
      await saveIntent().and(page.locator(":disabled")).waitFor({ timeout });
    };
    /** Holds each request of `wait` until `goOn`, then answers it with `answer`. */
    const hold = async (wait: Wait, answer: (route: Route) => Promise<void> = (route) => route.continue()) => {
      let goOn!: () => void;
      let reached!: () => void;
      const gate = new Promise<void>((resolve) => (goOn = resolve));
      const waits = new Promise<void>((resolve) => (reached = resolve));
      await page.route(WAITS[wait], async (route) => {
        if (route.request().method() === "OPTIONS") return route.continue();
        reached();
        await gate;
        await answer(route);
      });
      return { goOn, waits };
    };
    /**
     * A new project in Fill with the camera "pan left" typed for a gap and not saved: the first one, or for a batch the
     * second of the two chosen. For the save of the prompt, a prompt is typed as well.
     */
    const open = async (action: Action, wait: Wait) => {
      const before = await page.getByTestId("project-name").textContent().catch(() => null);
      await projectWithCuts(env, 3);
      await page.waitForFunction((last) => document.querySelector("[data-testid=project-name]")?.textContent !== last, before);
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      // Not `settleGapClassification`: it clears the finished jobs in the core, and the answer to the page's own request
      // for the classification can come after that. The page then lists a job that is over, and Close asks about it.
      await settleShownGap(env, page);
      await show("advanced");
      if (action === "evaluate") {
        const [cutA, cutB] = (await call(env.client.api.GET("/project"))).project.cuts;
        await call(env.client.api.POST("/jobs", { body: {
          pluginId: "generate.fake-blend", input: { cut_a: cutA!.src, cut_b: cutB!.src, count: 1 }, gap: [cutA!.id, cutB!.id], seed: 3,
        } }));
        await page.getByTestId("candidate-item").first().waitFor({ timeout: 15_000 });
        await page.getByTestId("evaluate-plugin-select").selectOption("evaluate.fake-similarity");
      } else await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      if (action === "batch") {
        for (const n of [0, 1]) await page.getByTestId("gap-batch-check").nth(n).check();
        await gaps().nth(1).click();
        await settleShownGap(env, page);
        await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      }
      await show("intent");
      await camera().fill("pan left");
      await show("advanced");
      if (wait === "save of the prompt") await prompt().fill("held back");
    };
    /** Clicks the button of `action`, and takes the camera back once the action waits. */
    const startAndTakeBack = async (action: Action, waits: Promise<void>) => {
      await page.getByTestId(action === "batch" ? "batch-generate-btn" : `${action}-btn`).click();
      await waits;
      await show("intent");
      assert.equal(await camera().inputValue(), "pan left");
      await camera().fill("");
    };

    for (const action of ACTIONS) for (const wait of Object.keys(WAITS) as Wait[])
      test(`${action}, held at the ${wait}: leaving names the intent, which the action still saves`, LIMIT, async () => {
        await open(action, wait);
        const { goOn, waits } = await hold(wait);
        let went: string;
        try {
          await startAndTakeBack(action, waits);
          await arrange();
          // A prompt being saved is waited for first; the check of the settings is not.
          if (wait === "save of the prompt") {
            await notice("Saving…").waitFor();
            goOn();
          }
          went = await leftOrStopped();
          goOn();
          await savedIs(["pan left"], "the action saves the text of the click");
        } finally {
          await unrouteAndWait(page, goOn);
        }
        assert.equal(went, "stopped", "Fill was left without a word, and the text taken back was saved after that");
        await notice(NOT_APPLIED).waitFor();
        assert.equal(await camera().inputValue(), "", "what the user saw last stays");
        await saveIntent().click();
        await savedIs([], "and can be saved");
        await intentSettled();
        await notice(NOT_APPLIED).waitFor({ state: "detached" });
        await settleShownGap(env, page); // no job is left for the next test
        await arrange();
        assert.equal(await leftOrStopped(), "left");
      });

    /** How an action ends without a save of the intent. */
    const REFUSED = JSON.stringify({ ok: false, issues: [{ loc: ["count"], message: "not good", type: "value_error" }], settings: null });
    const answerCheck = (route: Route) => route.fulfill({ status: 200, contentType: "application/json", headers: { "Access-Control-Allow-Origin": env.origin }, body: REFUSED });
    for (const action of ACTIONS) for (const { what, wait, end } of [
      { what: "its settings are refused", wait: "settings check", end: answerCheck },
      { what: "the check of its settings fails", wait: "settings check", end: (route: Route) => route.abort() },
      { what: "the prompt cannot be saved", wait: "save of the prompt", end: (route: Route) => route.abort() },
    ] as const) test(`${action}: ${what}: the intent taken back is no change any more, and nothing of it is saved`, LIMIT, async () => {
      await open(action, wait);
      const { goOn, waits } = await hold(wait, end);
      try {
        await startAndTakeBack(action, waits);
        goOn();
        await (action === "evaluate" && end === answerCheck ? page.getByTestId("evaluate-panel").getByText("not good") : error()).first().waitFor();
        await intentSettled();
      } finally {
        await unrouteAndWait(page, goOn);
      }
      await arrange();
      assert.equal(await leftOrStopped(), "left");
      assert.equal(puts, 0);
    });

    test("an intent that was not taken back stays a change when the action ends without a save", LIMIT, async () => {
      await open("generate", "settings check");
      const { goOn, waits } = await hold("settings check", answerCheck);
      try {
        await page.getByTestId("generate-btn").click();
        await waits;
        goOn();
        await error().waitFor();
      } finally {
        await unrouteAndWait(page, goOn);
      }
      await show("intent");
      assert.equal(await camera().inputValue(), "pan left");
      await arrange();
      assert.equal(await leftOrStopped(), "stopped");
      await notice(NOT_APPLIED).waitFor();
      await saveIntent().click();
      await savedIs(["pan left"], "it can still be saved");
      await intentSettled();
      await notice(NOT_APPLIED).waitFor({ state: "detached" });
    });

    test("a click with a seed that is no number leaves no mark", LIMIT, async () => {
      await open("generate", "settings check");
      await page.getByTestId("generate-seed").fill("-1");
      await page.getByTestId("generate-btn").click();
      await error().filter({ hasText: "Seed must be" }).waitFor();
      await show("intent");
      await camera().fill("");
      await intentSettled();
      await arrange();
      assert.equal(await leftOrStopped(), "left");
    });

    test("another gap on screen: leaving still names the intent of the gap that is saved", LIMIT, async () => {
      await open("generate", "settings check");
      const { goOn, waits } = await hold("settings check");
      try {
        await startAndTakeBack("generate", waits);
        await gaps().nth(1).click();
        await arrange();
        assert.equal(await leftOrStopped(), "stopped");
        await notice(NOT_APPLIED).waitFor();
        goOn();
        await savedIs(["pan left"], "the first gap is saved");
      } finally {
        await unrouteAndWait(page, goOn);
      }
      await gaps().nth(0).click();
      assert.equal(await camera().inputValue(), "");
      await settleShownGap(env, page);
    });

    test("a second action that ends without a save leaves the mark of the first", LIMIT, async () => {
      await open("generate", "save of the prompt");
      const { goOn, waits } = await hold("save of the prompt");
      try {
        await startAndTakeBack("generate", waits);
        await page.route(WAITS["settings check"], answerCheck);
        await page.getByTestId("preview-btn").click();
        await error().filter({ hasText: "Check the generation settings" }).waitFor();
        await arrange();
        await notice("Saving…").waitFor();
        goOn();
        assert.equal(await leftOrStopped(), "stopped");
        await notice(NOT_APPLIED).waitFor();
        await savedIs(["pan left"], "the first action saves");
      } finally {
        await unrouteAndWait(page, goOn);
      }
      assert.equal(await camera().inputValue(), "");
      await settleShownGap(env, page);
    });

    for (const ends of ["saves", "fails"] as const)
      test(`a text saved without its last space, put back while a batch waits, with a refused Preview after it: the batch ${ends}`, LIMIT, async () => {
        await open("batch", "settings check"); // no prompt is typed yet: Save intent comes first
        await show("intent");
        await camera().fill("pan ");
        await saveIntent().click();
        await savedIs(["pan"], "saved without the space");
        await intentSettled();
        await camera().fill("zoom");
        await show("advanced");
        await prompt().fill("held back");
        const { goOn, waits } = await hold("save of the prompt", (route) => (ends === "saves" ? route.continue() : route.abort()));
        try {
          await page.getByTestId("batch-generate-btn").click();
          await waits;
          await show("intent");
          await camera().fill("pan ");
          await page.route(WAITS["settings check"], answerCheck);
          await page.getByTestId("preview-btn").click();
          await error().filter({ hasText: "Check the generation settings" }).waitFor();
          if (ends === "saves") {
            await camera().fill("pan");
            await arrange();
            await notice("Saving…").waitFor();
            goOn();
            const went = await leftOrStopped();
            await savedIs(["zoom"], "the batch saves the text of the click");
            assert.equal(went, "stopped", "Fill was left without a word, and the text taken back was saved after that");
            await notice(NOT_APPLIED).waitFor();
            assert.equal(await camera().inputValue(), "pan");
          } else {
            goOn();
            await page.getByTestId("prompt-refused").waitFor();
            await intentSettled();
            assert.equal(await camera().inputValue(), "pan ", "the space stays on screen");
          }
        } finally {
          await unrouteAndWait(page, goOn);
        }
        if (ends === "saves") return settleShownGap(env, page); // no job is left for the next test
        await arrange();
        assert.equal(await leftOrStopped(), "left");
        assert.deepEqual(await saved(), ["pan"]);
      });

    test("an intent saved while Generate waits is no change any more: the older one is not written over it", LIMIT, async () => {
      await open("generate", "save of the prompt");
      const { goOn, waits } = await hold("save of the prompt");
      try {
        await page.getByTestId("generate-btn").click();
        await waits;
        await show("intent");
        await camera().fill("zoom");
        await saveIntent().click();
        await savedIs(["zoom"], "saved while Generate waits");
        await intentSettled();
        const job = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith("/jobs"), { timeout: 15_000 });
        goOn();
        await job;
      } finally {
        await unrouteAndWait(page, goOn);
      }
      assert.deepEqual(await saved(), ["zoom"]);
      assert.equal(puts, 1);
      assert.equal(await camera().inputValue(), "zoom");
      await settleShownGap(env, page);
    });

    test("a check that is never answered does not keep the user in, and saves nothing in the next project", LIMIT, async () => {
      await open("generate", "settings check");
      const { goOn, waits } = await hold("settings check");
      try {
        await startAndTakeBack("generate", waits);
        const close = () => page.evaluate(() =>
          (globalThis as unknown as { __komaDirectorMockDriver: { clickMenu(command: string): void } }).__komaDirectorMockDriver.clickMenu("project.close"));
        await close();
        await notice(NOT_APPLIED).waitFor({ timeout: 4_000 }); // at once: nothing is being saved that could be waited for
        await page.waitForTimeout(1_100); // from then on the same again counts
        await close();
        await page.getByTestId("fill-workspace").waitFor({ state: "detached" });
        await projectWithCuts(env, 3);
        await page.getByTestId("project-name").waitFor();
        await page.getByTestId("workspace-fill").click();
        await page.getByTestId("fill-workspace").waitFor();
        const checked = page.waitForResponse((response) => response.url().endsWith("/validate"));
        goOn();
        await checked;
      } finally {
        await unrouteAndWait(page, goOn);
      }
      await show("intent");
      assert.equal(await camera().inputValue(), "");
      await arrange();
      assert.equal(await leftOrStopped(), "left");
      assert.deepEqual(await saved(), []);
      assert.equal(puts, 0);
    });
  });
}
