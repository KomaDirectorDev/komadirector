// Save and Save as in the top bar and by shortcut, in Chromium and WebKit with the mock shell:
// which one is available for an untitled, a saved and no project, and that typing never swallows the shortcut.
// For a saved project, Save sends typed prompts and lengths, waits for edits on their way, and says "Saved." only
// when none failed and nothing is left unapplied.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page, Request } from "playwright-core";
import { BROWSERS, type Env, browserNames, fetchRoute, openUi, projectSwitch, projectWithCuts, reloadSettledWorkspace, saveOnFailure, settleGapClassification, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type Driver = { stubSaveDialog(path: string | null): void; clickMenu(command: string): void; readonly disabledMenu: readonly string[] };
type WithDriver = { __komaDirectorMockDriver: Driver };

for (const name of browserNames) {
  describe(`Save and Save as (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `save-menu (${name})`));

    before(async () => {
      env = await startEnv({ untitled: true });
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const stubSave = (target: string | null) =>
      page.evaluate((t) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubSaveDialog(t), target);
    const clickMenu = (command: string) =>
      page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
    /** The buttons and what the shell was told to disable, once they match `disabled`. */
    const commandsAre = async (disabled: string[]) => {
      await page.waitForFunction(
        (want) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.disabledMenu.join() === want,
        disabled.join(),
        { timeout: 10_000 },
      );
      assert.equal(await page.getByTestId("save").isDisabled(), disabled.includes("project.save"));
      assert.equal(await page.getByTestId("save-as").isDisabled(), disabled.includes("project.saveAs"));
    };

    test("Untitled: both are available; Ctrl+S while typing keeps the text and types nothing", async () => {
      await commandsAre([]);
      await page.getByTestId("workspace-arrange").click();
      await page.keyboard.press("Control+,");
      const field = page.getByTestId("settings-dialog").locator("#comfyui-url");
      await field.fill("half typed");
      await stubSave(null); // cancelled
      await field.press("Control+s");
      assert.equal(await field.inputValue(), "half typed");
      assert.equal((await call(env.client.api.GET("/project"))).untitled, true, "a cancelled Save changes nothing");
      await page.keyboard.press("Escape");
      await commandsAre([]);
    });

    test("Untitled: the Save button saves to the chosen folder, and Save as goes off with its reason", async () => {
      const target = path.join(env.work, "ep01");
      await stubSave(target);
      await page.getByRole("button", { name: "Save", exact: true }).click();
      await page.getByTestId("project-name").filter({ hasText: /^ep01$/ }).waitFor();
      assert.equal(existsSync(path.join(target, "project.json")), true);
      await commandsAre(["project.saveAs"]);
      assert.match((await page.getByTestId("save-as").getAttribute("title")) ?? "", /only for an Untitled project/);
    });

    test("saved project: Ctrl+Shift+S and the menu command say why Save as cannot run", async () => {
      const notice = page.getByTestId("save-notice");
      for (const ask of [() => page.keyboard.press("Control+Shift+S"), () => clickMenu("project.saveAs")]) {
        await ask();
        await notice.filter({ hasText: "only for an Untitled project" }).waitFor({ timeout: 5_000 });
        assert.equal(await notice.getAttribute("role"), "status");
        await notice.getByRole("button", { name: "Dismiss" }).click();
        await notice.waitFor({ state: "detached" });
      }
    });

    test("no project: both are off and Ctrl+S says so; New turns them on", async () => {
      await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
      await page.getByTestId("no-project").waitFor();
      await commandsAre(["project.save", "project.saveAs"]);
      await page.keyboard.press("Control+S");
      await page.getByTestId("save-notice").filter({ hasText: "No project is open." }).waitFor({ timeout: 5_000 });
      await clickMenu("project.new");
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await commandsAre([]);
      assert.equal(await page.getByTestId("save-notice").count(), 0);
    });

    // ---------------------------------------------------------------- Save on a saved project
    const notice = () => page.getByTestId("save-notice");
    const says = (kind: "info" | "saved" | "failed", text: string | RegExp) =>
      page.locator(`[data-testid=save-notice][data-kind=${kind}]`).filter({ hasText: text }).waitFor({ timeout: 10_000 });
    const prompt = () => page.getByTestId("gap-prompt");
    const gap = async () => (await call(env.client.api.GET("/project"))).project.gaps[0]!;
    /** Holds requests for `url` until `release`; `sent` resolves when the first one is held. */
    const hold = async (url: string) => {
      let release!: () => void;
      let markSent!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      const sent = new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`no request for ${url} within 10 s`)), 10_000);
        markSent = () => {
          clearTimeout(timer);
          resolve();
        };
      });
      await page.route(url, async (route) => {
        markSent();
        await gate;
        await route.continue();
      });
      return { release, sent };
    };
    /** Opens a new saved project with two cuts in Fill, its prompt field showing. */
    const openFill = async (cuts = 2) => {
      const before = await page.getByTestId("project-name").textContent();
      await projectWithCuts(env, cuts);
      await page.waitForFunction((name) => document.querySelector("[data-testid=project-name]")?.textContent !== name, before);
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      await settleGapClassification(env);
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      await prompt().waitFor();
    };

    test("saved project: with nothing left to write, Save says Saved. for a moment", async () => {
      await openFill();
      await commandsAre(["project.saveAs"]);
      await page.keyboard.press("Control+S");
      await says("saved", /^Saved\./);
      assert.equal(await notice().getAttribute("role"), "status");
      await notice().waitFor({ state: "detached", timeout: 10_000 });
    });

    test("saved project: a prompt being typed is saved, the same by shortcut, menu and button", async () => {
      const ways = {
        shortcut: () => prompt().press("Control+s"),
        menu: () => clickMenu("project.save"),
        button: () => page.getByTestId("save").click(),
      };
      for (const [way, save] of Object.entries(ways)) {
        await prompt().fill(`typed, then ${way}`);
        await save();
        await says("saved", /^Saved\./);
        assert.equal((await gap()).prompt.text, `typed, then ${way}`);
        assert.equal(await prompt().inputValue(), `typed, then ${way}`);
        await page.getByTestId("dismiss-save-notice").click();
      }
    });

    test("saved project: a refused write shows its error, never Saved., and Save tries again", async () => {
      await page.route("**/gaps/*/*/prompt", (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "ProjectWriteError", message: "cannot save project.json: No space left on device" } }),
      }));
      try {
        for (const save of [() => prompt().press("Control+s"), () => page.getByTestId("save").click()]) {
          await prompt().fill("no room for this");
          await save();
          await says("failed", "No space left on device");
          assert.equal(await notice().getAttribute("role"), "alert");
          assert.equal(await prompt().inputValue(), "no room for this", "the text stays");
        }
      } finally {
        await unrouteAndWait(page);
      }
      await prompt().press("Control+s");
      await says("saved", /^Saved\./);
      assert.equal((await gap()).prompt.text, "no room for this");
    });

    test("saved project: Save sends a negative prompt being typed; refused, it never says Saved.", async () => {
      const negative = page.getByTestId("gap-negative-prompt");
      const { text } = (await gap()).prompt;
      await page.route("**/gaps/*/*/prompt", (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "ProjectWriteError", message: "cannot save project.json: No space left on device" } }),
      }));
      try {
        await negative.fill("blurry, extra fingers");
        await negative.press("Control+s");
        await says("failed", "No space left on device");
        assert.equal(await negative.inputValue(), "blurry, extra fingers", "the text stays");
        assert.equal((await gap()).prompt.negative, "");
      } finally {
        await unrouteAndWait(page);
      }
      await negative.press("Control+s");
      await says("saved", /^Saved\./);
      assert.deepEqual((await gap()).prompt, { text, by: null, negative: "blurry, extra fingers" }, "the prompt is unchanged");
      // Another client's change (the assistant, another window) reaches a field with nothing unsaved in it.
      const { after, before } = await gap();
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", { params: { path: { after, before } }, body: { negative: "from elsewhere" } }));
      await page.waitForFunction(() => document.querySelector<HTMLInputElement>("[data-testid=gap-negative-prompt]")?.value === "from elsewhere");
      await page.getByTestId("dismiss-save-notice").click();
    });

    test("saved project: Save waits for a late answer before it says Saved.", async () => {
      const { release, sent } = await hold("**/gaps/*/*/prompt");
      try {
        await prompt().fill("slow disk");
        await prompt().press("Control+s");
        await sent;
        await says("info", "Saving…");
        await commandsAre(["project.save", "project.saveAs"]);
        await page.waitForTimeout(500); // long enough for a wrong "Saved." to show
        assert.equal(await notice().getAttribute("data-kind"), "info");
        release();
        await says("saved", /^Saved\./);
        await commandsAre(["project.saveAs"]);
        assert.equal((await gap()).prompt.text, "slow disk");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("saved project: a length typed on the timeline is saved", async () => {
      await page.getByTestId("workspace-timeline").click();
      await page.locator(".timeline-clip button").first().click();
      const frames = page.getByLabel("Duration in frames");
      await frames.fill("37");
      await frames.press("Control+s");
      await says("saved", /^Saved\./);
      assert.ok((await call(env.client.api.GET("/project"))).project.timeline.some((item) => item.durationFrames === 37));
    });

    // ------------------------------------------- typing on while a save is on its way
    /** Counts script writes to the field's value: any write moves the cursor, also when the text ends up right. */
    const watchWrites = (field: Locator) => field.evaluate((node: HTMLInputElement) => {
      const own = Object.getOwnPropertyDescriptor(node, "value")!; // React's tracker
      node.dataset["writes"] = "";
      Object.defineProperty(node, "value", {
        configurable: true,
        get: () => own.get!.call(node) as string,
        set: (next: string) => {
          node.dataset["writes"] += `[${next}]`;
          own.set!.call(node, next);
        },
      });
    });
    const caret = (field: Locator) =>
      field.evaluate((node: HTMLTextAreaElement) => ({ text: node.value, at: [node.selectionStart, node.selectionEnd], writes: node.dataset["writes"] }));
    const PROMPTS = "**/gaps/*/*/prompt";
    /** Saves "old text" and puts the cursor after "old". */
    const startInOldText = async () => {
      await prompt().fill("old text");
      await prompt().press("Control+s");
      await says("saved", /^Saved\./);
      await page.getByTestId("dismiss-save-notice").click();
      await prompt().focus();
      await prompt().evaluate((node: HTMLTextAreaElement) => node.setSelectionRange(3, 3));
      await watchWrites(prompt());
    };

    test("saved project: text typed while Save waits stays, with the cursor, and is saved before Saved.", async () => {
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      for (const save of [() => page.keyboard.press("Control+s"), () => clickMenu("project.save")]) {
        await startInOldText();
        const { release, sent } = await hold(PROMPTS);
        try {
          await page.keyboard.type(" NEW SENTENCE");
          await save();
          await sent;
          assert.deepEqual(await caret(prompt()), { text: "old NEW SENTENCE text", at: [16, 16], writes: "" }, "while the save is on its way");
          await page.keyboard.type("xy");
          assert.deepEqual(await caret(prompt()), { text: "old NEW SENTENCExy text", at: [18, 18], writes: "" });
          assert.equal(await notice().getAttribute("data-kind"), "info");
          release();
          await says("saved", /^Saved\./);
          assert.equal((await gap()).prompt.text, "old NEW SENTENCExy text", "Saved. covers what was typed meanwhile");
          assert.deepEqual(await caret(prompt()), { text: "old NEW SENTENCExy text", at: [18, 18], writes: "" }, "after Saved.");
          assert.equal(await page.getByTestId("save-prompt").isDisabled(), true);
        } finally {
          await unrouteAndWait(page, release);
        }
        await page.getByTestId("dismiss-save-notice").click();
      }
    });

    test("saved project: a refused save keeps the text typed before and after it, and the cursor", async () => {
      await startInOldText();
      let refuse!: () => void;
      const gate = new Promise<void>((resolve) => (refuse = resolve));
      const asked = page.waitForRequest(PROMPTS);
      await page.route(PROMPTS, async (route) => {
        await gate;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          headers: { "Access-Control-Allow-Origin": env.origin },
          body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
        });
      });
      try {
        await page.keyboard.type(" one");
        await page.keyboard.press("Control+s");
        await asked;
        await page.keyboard.type(" two");
        refuse();
        await says("failed", "No space left on device");
        assert.deepEqual(await caret(prompt()), { text: "old one two text", at: [11, 11], writes: "" });
        assert.equal((await gap()).prompt.text, "old text");
      } finally {
        await unrouteAndWait(page, refuse);
      }
      await page.keyboard.press("Control+s");
      await says("saved", /^Saved\./);
      assert.equal((await gap()).prompt.text, "old one two text");
    });

    test("saved project: a prompt refused on leaving its field says why until it is saved, also from another gap", async () => {
      await openFill(3);
      const refused = page.getByTestId("prompt-refused");
      const negative = page.getByTestId("gap-negative-prompt");
      await page.route(PROMPTS, (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
      }));
      const button = page.getByTestId("save-prompt");
      try {
        await prompt().fill("no room for this");
        const at = await button.boundingBox();
        await prompt().blur();
        await refused.filter({ hasText: /^The prompt is not saved: No space left on device\. The text stays in its field\.$/ }).waitFor({ timeout: 10_000 });
        assert.equal(await refused.getAttribute("role"), "alert");
        assert.deepEqual(await button.boundingBox(), at, "nothing moves under the pointer");
        assert.equal(await prompt().inputValue(), "no room for this");
        await negative.fill("nor for this");
        await negative.blur();
        await refused.filter({ hasText: "The prompt and the negative prompt are not saved: No space left on device." }).waitFor({ timeout: 10_000 });
        // Another gap names the one it is about.
        const { after, before } = await gap();
        await page.getByTestId("gap-select").nth(1).click();
        await refused.filter({ hasText: `The prompt and the negative prompt of ${after}→${before} are not saved` }).waitFor({ timeout: 5_000 });
        await page.getByTestId("gap-select").nth(0).click();
      } finally {
        await unrouteAndWait(page);
      }
      await button.click();
      await refused.waitFor({ state: "detached", timeout: 10_000 });
      assert.deepEqual((await gap()).prompt, { text: "no room for this", by: null, negative: "nor for this" });
      await prompt().fill("typed again");
      assert.equal(await refused.count(), 0, "a saved refusal does not come back");
      await prompt().blur();
      await settleGapClassification(env); // no job is left for the next test
      await openFill(); // the next tests start from a project with one gap
    });

    test("saved project: leaving the field twice while the first save waits sends the second after it", async () => {
      const bodies: string[] = [];
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route(PROMPTS, async (route) => {
        bodies.push((route.request().postDataJSON() as { text: string }).text);
        await gate;
        await route.continue();
      });
      try {
        await prompt().fill("first");
        await prompt().blur();
        await prompt().fill("second");
        await prompt().blur();
        await page.waitForTimeout(300); // long enough for a second request to go out
        assert.deepEqual(bodies, ["first"], "the core never gets two texts of one gap at once");
        assert.equal(await prompt().inputValue(), "second");
        await page.keyboard.press("Control+s");
        release();
        await says("saved", /^Saved\./);
        assert.deepEqual(bodies, ["first", "second"]);
        assert.equal((await gap()).prompt.text, "second");
        assert.equal(await prompt().inputValue(), "second");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("saved project: moving to another gap while a save waits mixes and loses no text", async () => {
      await openFill(3);
      const gaps = page.getByTestId("gap-select");
      assert.equal(await gaps.count(), 2);
      const { release, sent } = await hold(PROMPTS);
      try {
        await gaps.nth(0).click();
        await prompt().fill("for gap one");
        await prompt().press("Control+s");
        await sent;
        await gaps.nth(1).click();
        assert.equal(await prompt().inputValue(), "");
        await prompt().fill("for gap two");
        await gaps.nth(0).click();
        assert.equal(await prompt().inputValue(), "for gap one", "shown before its save is answered");
        await gaps.nth(1).click();
        assert.equal(await prompt().inputValue(), "for gap two");
        release();
        await says("saved", /^Saved\./);
        const texts = (await call(env.client.api.GET("/project"))).project.gaps.map((g) => g.prompt.text).sort();
        assert.deepEqual(texts, ["for gap one", "for gap two"]);
        // A prompt from elsewhere still reaches a field with nothing unsaved in it.
        const second = (await call(env.client.api.GET("/project"))).project.gaps.find((g) => g.prompt.text === "for gap two")!;
        await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", {
          params: { path: { after: second.after, before: second.before } }, body: { text: "from the assistant", by: null },
        }));
        await page.waitForFunction(() => document.querySelector<HTMLTextAreaElement>("[data-testid=gap-prompt]")?.value === "from the assistant");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("saved project: texts typed on during a slow batch stay saved; its jobs get the texts of the click", async () => {
      await openFill(3);
      const negative = page.getByTestId("gap-negative-prompt");
      const checks = page.getByTestId("gap-batch-check");
      await checks.nth(0).check();
      await checks.nth(1).check();
      await page.getByTestId("gap-select").nth(0).click();
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      const submitted: { prompt?: string; negative_prompt?: string }[] = [];
      const onRequest = (request: Request) => {
        if (request.method() !== "POST" || !new URL(request.url()).pathname.endsWith("/jobs")) return;
        const body = request.postDataJSON() as { pluginId: string; input: { prompt?: string; negative_prompt?: string } };
        if (body.pluginId === "generate.fake-blend") submitted.push(body.input);
      };
      page.on("request", onRequest);
      const { release, sent } = await hold(PROMPTS);
      try {
        await prompt().fill("old text");
        await negative.fill("old negative");
        await page.getByTestId("batch-generate-btn").click();
        await sent;
        // The batch waits for its first save; these are typed and sent after it.
        await prompt().fill("new text");
        await prompt().blur();
        await negative.fill("new negative");
        await negative.blur();
        release();
        for (let i = 0; i < 100 && submitted.length < 2; i += 1) await page.waitForTimeout(100);
        assert.equal(submitted.length, 2, "both gaps are submitted");
      } finally {
        page.off("request", onRequest);
        await unrouteAndWait(page, release);
      }
      assert.deepEqual([submitted[0]!.prompt, submitted[0]!.negative_prompt], ["old text", "old negative"], "the job has the texts of the click");
      const saved = (await call(env.client.api.GET("/project"))).project.gaps.map((g) => g.prompt).find((p) => p.text !== "");
      assert.deepEqual(saved, { text: "new text", by: null, negative: "new negative" }, "the old texts are not written again");
      assert.deepEqual([await prompt().inputValue(), await negative.inputValue()], ["new text", "new negative"]);
      await settleGapClassification(env); // no job is left for the next test
    });

    for (const { saveNew, typed } of [{ saveNew: true, typed: "new intent" }, { saveNew: false, typed: "new intent" }, { saveNew: false, typed: "" }]) test(typed === ""
      ? "saved project: an intent cleared again during a slow batch stays cleared on screen; the one of the click is saved"
      : saveNew ? "saved project: an intent saved during a slow batch stays; the gap's job gets the one of the click"
      : "saved project: an intent only edited during a slow batch is not applied; the one of the click is", async () => {
      const saveIntent = page.getByRole("button", { name: "Save intent" });
      await openFill(3);
      const intent = () => page.getByTestId("intent-card").locator("textarea").first();
      const toggle = () => page.getByTestId("fill-advanced-toggle").click();
      const gaps = page.getByTestId("gap-select");
      const checks = page.getByTestId("gap-batch-check");
      await checks.nth(0).check();
      await checks.nth(1).check();
      // The second gap has an intent that is not saved yet when the batch starts.
      await gaps.nth(1).click();
      await toggle();
      await intent().fill("old intent");
      await toggle();
      await gaps.nth(0).click();
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      const submitted: (string | undefined)[] = [];
      const onRequest = (request: Request) => {
        if (request.method() !== "POST" || !new URL(request.url()).pathname.endsWith("/jobs")) return;
        const body = request.postDataJSON() as { pluginId: string; input: { intent?: { description: string } | null } };
        if (body.pluginId === "generate.fake-blend") submitted.push(body.input.intent?.description);
      };
      page.on("request", onRequest);
      const intents = async () => (await call(env.client.api.GET("/project"))).project.gaps.flatMap((g) => g.intent?.description || []);
      // The batch waits for the first gap's prompt, before it comes to the second gap.
      const { release, sent } = await hold(PROMPTS);
      try {
        await prompt().fill("held back");
        await page.getByTestId("batch-generate-btn").click();
        await sent;
        await gaps.nth(1).click();
        await toggle();
        await intent().fill(typed);
        if (saveNew) {
          await saveIntent.click();
          for (let i = 0; i < 100 && !(await intents()).includes("new intent"); i += 1) await page.waitForTimeout(50);
        }
        assert.deepEqual(await intents(), saveNew ? ["new intent"] : [], "what is saved while the batch waits");
        release();
        for (let i = 0; i < 100 && submitted.length < 2; i += 1) await page.waitForTimeout(100);
      } finally {
        page.off("request", onRequest);
        await unrouteAndWait(page, release);
      }
      assert.deepEqual(submitted, [undefined, "old intent"], "the second job has the intent of the click");
      assert.deepEqual(await intents(), [saveNew ? "new intent" : "old intent"]);
      assert.equal(await intent().inputValue(), typed);
      if (!saveNew) {
        // Still a draft, which Save names and does not apply; applied here, so the next test can leave Fill.
        await intent().press("Control+s");
        await notice().filter({ hasText: "Not applied yet, so not saved: the intent (Save intent)" }).waitFor({ timeout: 10_000 });
        await saveIntent.click();
        const applied = typed === "" ? [] : [typed];
        for (let i = 0; i < 100 && JSON.stringify(await intents()) !== JSON.stringify(applied); i += 1) await page.waitForTimeout(50);
        assert.deepEqual(await intents(), applied);
        await saveIntent.and(page.locator(":disabled")).waitFor();
      }
      await settleGapClassification(env); // no job is left for the next test
    });

    test("saved project: a batch still running after Fill was left writes no older intent over one saved since", async () => {
      await openFill(3);
      const card = page.getByTestId("intent-card");
      const toggle = () => page.getByTestId("fill-advanced-toggle").click();
      const gaps = page.getByTestId("gap-select");
      const intents = async () => (await call(env.client.api.GET("/project"))).project.gaps.flatMap(({ intent }) =>
        intent && (intent.description || intent.camera) ? [[intent.description, intent.camera]] : []);
      for (const n of [0, 1]) await page.getByTestId("gap-batch-check").nth(n).check();
      await gaps.nth(1).click();
      await toggle();
      await card.locator("textarea").first().fill("old intent");
      await toggle();
      await gaps.nth(0).click();
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      // The batch waits for the first gap's job, before it comes to the second gap.
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      const generates = (request: Request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith("/jobs") &&
        (request.postDataJSON() as { pluginId: string }).pluginId === "generate.fake-blend";
      let submitted = 0;
      await page.route("**/jobs", async (route) => {
        if (generates(route.request()) && (submitted += 1) === 1) await gate;
        await route.continue();
      });
      try {
        const asked = page.waitForRequest(generates, { timeout: 10_000 });
        await page.getByTestId("batch-generate-btn").click();
        await asked;
        // Fill is left without the old intent, and shown again.
        await page.getByTestId("workspace-arrange").click();
        await says("failed", "Not applied yet, so not saved: the intent (Save intent)");
        await page.waitForTimeout(1_100); // from then on the same again counts
        await page.getByTestId("workspace-arrange").click();
        await page.getByTestId("cut-count").waitFor();
        await page.getByTestId("workspace-fill").click();
        await gaps.nth(1).click();
        await card.getByLabel("Camera", { exact: true }).fill("pan left");
        await Promise.all([
          page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/intent") && response.status() === 200),
          page.getByRole("button", { name: "Save intent" }).click(),
        ]);
        await card.locator("button:disabled").filter({ hasText: "Save intent" }).waitFor();
        const second = page.waitForResponse((response) => generates(response.request()) && response.ok() && submitted === 2, { timeout: 15_000 });
        release();
        await second; // it goes out after the batch dealt with the intent of its gap
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.deepEqual(await intents(), [["", "pan left"]]);
      await settleGapClassification(env); // no job is left for the next test
    });

    const isIntentPut = (request: Request) => request.method() === "PUT" && request.url().endsWith("/intent");
    /** Whether an older save of an intent is held back (it waits or is given up) or sent once it has come to its turn. Ask before that. */
    const olderSaveTurn = () => Promise.race([
      page.waitForEvent("console", { predicate: (message) => /^fill: (an intent waits|a newer intent)/.test(message.text()), timeout: 15_000 }).then(() => "held back"),
      page.waitForRequest(isIntentPut, { timeout: 15_000 }).then(() => "sent"),
    ]);

    /**
     * What a batch, Generate or Evaluate started before Fill was left does with the intent given up then, while a newer
     * save of the same gap has no answer. `answer`: `late` and `lost` ones were saved by the core, a `missing` one too, but
     * the job must not wait for it; a `held` save reaches the core only later, and is of the same field.
     */
    for (const { by, answer } of [
      { by: "batch", answer: "late" }, { by: "batch", answer: "lost" }, { by: "batch", answer: "held" },
      { by: "batch", answer: "missing" },
      { by: "generate", answer: "late" }, { by: "evaluate", answer: "late" },
    ] as const) test(`saved project: ${by} started before Fill was left writes no older intent while the answer to a newer save is ${answer}`, async () => {
      await openFill(3);
      const card = page.getByTestId("intent-card");
      const description = card.locator("textarea").first();
      const toggle = () => page.getByTestId("fill-advanced-toggle").click();
      const gaps = page.getByTestId("gap-select");
      const at = by === "batch" ? 1 : 0;
      const pluginId = by === "evaluate" ? "evaluate.fake-similarity" : "generate.fake-blend";
      const starts = (request: Request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith("/jobs") &&
        (request.postDataJSON() as { pluginId: string }).pluginId === pluginId;
      if (by === "evaluate") {
        const [cutA, cutB] = (await call(env.client.api.GET("/project"))).project.cuts;
        await call(env.client.api.POST("/jobs", { body: {
          pluginId: "generate.fake-blend", input: { cut_a: cutA!.src, cut_b: cutB!.src, count: 1 }, gap: [cutA!.id, cutB!.id], seed: 3,
        } }));
        await page.getByTestId("candidate-item").first().waitFor({ timeout: 15_000 });
        await page.getByTestId("evaluate-plugin-select").selectOption(pluginId);
      } else await page.getByTestId("generate-plugin-select").selectOption(pluginId);
      if (by === "batch") for (const n of [0, 1]) await page.getByTestId("gap-batch-check").nth(n).check();
      await gaps.nth(at).click();
      await toggle();
      await description.fill("old intent");
      await toggle();
      // The batch waits for the first gap's job, the others for the check of their settings.
      const step = by === "batch" ? starts : (request: Request) => request.method() === "POST" && request.url().endsWith("/validate");
      const gate = () => {
        let open!: () => void;
        const opened = new Promise<void>((resolve) => (open = resolve));
        return { open, opened };
      };
      const [goOn, reached, newerAnswer] = [gate(), gate(), gate()];
      const jobs: (string | undefined)[] = [];
      let puts = 0;
      const onRequest = (request: Request) => {
        if (isIntentPut(request)) puts += 1;
        if (starts(request)) jobs.push((request.postDataJSON() as { input: { intent?: { description: string } | null } }).input.intent?.description);
      };
      page.on("request", onRequest);
      let held = false;
      await page.route(by === "batch" ? "**/jobs" : "**/validate", async (route) => {
        if (step(route.request()) && !held) {
          held = true;
          await goOn.opened;
        }
        await route.continue();
      });
      try {
        const asked = page.waitForRequest(step, { timeout: 10_000 });
        await page.getByTestId(by === "batch" ? "batch-generate-btn" : `${by}-btn`).click();
        await asked;
        await page.getByTestId("workspace-arrange").click();
        await says("failed", "Not applied yet, so not saved: the intent (Save intent)");
        await page.waitForTimeout(1_100); // from then on the same again counts
        await page.getByTestId("workspace-arrange").click();
        await page.getByTestId("cut-count").waitFor();
        await page.getByTestId("workspace-fill").click();
        await gaps.nth(at).click();
        await page.route("**/gaps/*/*/intent", async (route) => {
          const response = answer === "held" ? undefined : await fetchRoute(route).finally(reached.open);
          reached.open();
          if (answer === "lost") return route.abort();
          await newerAnswer.opened;
          await (response ? route.fulfill({ response }) : route.continue());
        }, { times: 1 });
        assert.equal(await description.inputValue(), "", "the old intent was given up");
        if (answer === "held") await description.fill("new intent");
        await card.getByLabel("Camera", { exact: true }).fill("pan left");
        const put = page.waitForRequest(isIntentPut, { timeout: 10_000 });
        await page.getByRole("button", { name: "Save intent" }).click();
        await put;
        await reached.opened;
        if (answer === "lost") await page.getByTestId("inspector-error").waitFor();
        const turn = olderSaveTurn();
        goOn.open();
        // Here and not only by what is saved: the core refuses the older one if the newer one happens to reach it first.
        assert.equal(await turn, "held back", "the older intent does not go out beside the newer one");
        if (answer !== "missing") newerAnswer.open();
        const sent = by === "batch" ? 2 : 1;
        for (let i = 0; i < 100 && jobs.length < sent; i += 1) await page.waitForTimeout(100);
        assert.equal(jobs.length, sent, "the job is submitted");
        newerAnswer.open();
      } finally {
        page.off("request", onRequest);
        await unrouteAndWait(page, [goOn.open, reached.open, newerAnswer.open]);
      }
      assert.equal(puts, 1, "only the newer intent is sent");
      assert.equal(jobs.at(-1), "old intent", "the job has the intent of the click");
      const intended = answer === "held" ? "new intent" : "";
      const saved = (await call(env.client.api.GET("/project"))).project.gaps.flatMap(({ intent }) =>
        intent && (intent.description || intent.camera) ? [[intent.description, intent.camera]] : []);
      assert.deepEqual(saved, [[intended, "pan left"]]);
      assert.equal(await description.inputValue(), intended);
      assert.equal(await page.getByTestId("saved-intent-changed").count(), 0, "nothing is asked");
      await card.locator("button:disabled").filter({ hasText: "Save intent" }).waitFor();
      await settleGapClassification(env); // no job is left for the next test
    });

    /**
     * A save of an intent that waits for an older one of its gap, and whose change the user takes back meanwhile: the save
     * will still write it, so the empty field is an unapplied change, which is named and stays.
     */
    const ARRANGE = () => page.getByTestId("workspace-arrange").click();
    for (const { what, field = "camera", then = ARRANGE, twice = false, otherGap = false, said = "failed", untitled = false } of [
      { what: "the camera, then Arrange" },
      { what: "the description, then Arrange", field: "description" },
      { what: "the camera, saved twice, then Arrange", twice: true },
      { what: "the camera, then another gap and Arrange", otherGap: true },
      { what: "the camera, then New", then: () => clickMenu("project.new") },
      { what: "the camera, then Close", then: () => clickMenu("project.close") },
      { what: "the camera, then Save", then: () => page.keyboard.press("Control+s"), said: "info" },
      { what: "the camera, then Save as", then: () => page.keyboard.press("Control+s"), said: "info", untitled: true },
    ] as { what: string; field?: "camera" | "description"; then?: () => Promise<void>; twice?: boolean; otherGap?: boolean; said?: "failed" | "info"; untitled?: boolean }[])
      test(`an intent taken back while its save waits for an older one is not applied: ${what}`, async () => {
        if (untitled) {
          await call(env.client.api.POST("/project/untitled"));
          const images = path.join(env.work, "images-of-untitled");
          await writeImages(images, 3);
          await call(env.client.api.POST("/cuts/import", { body: { folder: images } }));
          await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
          await page.getByTestId("workspace-fill").click();
          await page.getByTestId("gap-select").nth(1).waitFor();
          await settleGapClassification(env);
          if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
          await stubSave(path.join(env.work, `queued-intent-${Date.now()}`));
        } else await openFill(3);
        const card = page.getByTestId("intent-card");
        const description = card.locator("textarea").first();
        const input = field === "camera" ? card.getByLabel("Camera", { exact: true }) : description;
        const toggle = () => page.getByTestId("fill-advanced-toggle").click();
        const gaps = page.getByTestId("gap-select");
        const saveIntent = card.getByRole("button", { name: "Save intent" });
        const intents = async () => (await call(env.client.api.GET("/project"))).project.gaps.flatMap(({ intent }) =>
          intent && (intent.description || intent.camera) ? [[intent.description, intent.camera]] : []);
        for (const n of [0, 1]) await page.getByTestId("gap-batch-check").nth(n).check();
        await gaps.nth(1).click();
        await toggle();
        await description.fill("old intent");
        await toggle();
        await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
        const generates = (request: Request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith("/jobs") &&
          (request.postDataJSON() as { pluginId: string }).pluginId === "generate.fake-blend";
        let puts = 0;
        const count = (request: Request) => void (puts += isIntentPut(request) ? 1 : 0);
        page.on("request", count);
        let goOn!: () => void;
        const firstJob = new Promise<void>((resolve) => (goOn = resolve));
        let jobs = 0;
        await page.route("**/jobs", async (route) => {
          if (generates(route.request()) && (jobs += 1) === 1) await firstJob;
          if (!untitled || jobs !== 2 || !generates(route.request())) return route.continue();
          // The core refuses Save as while a job runs: the second one is answered with the first, which is over.
          const finished = async () => (await call(env.client.api.GET("/jobs"))).jobs.find((job) => job.pluginId === "generate.fake-blend" && job.state === "succeeded");
          for (let i = 0; i < 100 && !(await finished()); i += 1) await page.waitForTimeout(50);
          await route.fulfill({ json: await finished(), headers: { "Access-Control-Allow-Origin": env.origin } });
        });
        let write!: () => void;
        const older = new Promise<void>((resolve) => (write = resolve));
        await page.route("**/gaps/*/*/intent", async (route) => {
          await older;
          await route.continue();
        }, { times: 1 });
        try {
          const asked = page.waitForRequest(generates, { timeout: 10_000 });
          await page.getByTestId("batch-generate-btn").click();
          await asked;
          await ARRANGE();
          await says("failed", "Not applied yet, so not saved: the intent (Save intent)");
          await page.waitForTimeout(1_100); // from then on the same again counts
          await ARRANGE();
          await page.getByTestId("cut-count").waitFor();
          await page.getByTestId("workspace-fill").click();
          await gaps.nth(1).click();
          assert.equal(await description.inputValue(), "", "the old intent was given up");
          const olderPut = page.waitForRequest(isIntentPut, { timeout: 10_000 });
          goOn();
          await olderPut;
          await input.fill("mine");
          const waits = page.waitForEvent("console", { predicate: (message) => message.text().startsWith("fill: an intent waits"), timeout: 10_000 });
          await saveIntent.click();
          await waits;
          if (twice) await saveIntent.click();
          await input.fill("");
          if (otherGap) await gaps.nth(0).click();
          await then();
          await (untitled ? page.getByTestId("save-as-progress").waitFor({ timeout: 10_000 }) : says("info", "Saving…")).catch(() => assert.fail("it does not wait for the save of the intent"));
          write();
          await says(said, "Not applied yet, so not saved: the intent (Save intent)");
        } finally {
          await unrouteAndWait(page, [goOn, write]);
          page.off("request", count);
        }
        assert.equal(puts, 2, "the older save and the one that waited");
        assert.deepEqual(await intents(), [field === "camera" ? ["old intent", "mine"] : ["mine", ""]], "both were asked for");
        if (otherGap) await gaps.nth(1).click();
        assert.equal(await input.inputValue(), "", "what the user saw last stays");
        await saveIntent.click();
        const last = field === "camera" ? [["old intent", ""]] : [];
        for (let i = 0; i < 100 && JSON.stringify(await intents()) !== JSON.stringify(last); i += 1) await page.waitForTimeout(50);
        assert.deepEqual(await intents(), last, "and can be saved");
        await card.locator("button:disabled").filter({ hasText: "Save intent" }).waitFor();
        await settleGapClassification(env); // no job is left for the next test
      });

    test("saved project: an intent put back while Generate waits stays on screen; the one of the click is saved", async () => {
      await openFill();
      const intent = () => page.getByTestId("intent-card").locator("textarea").first();
      const toggle = () => page.getByTestId("fill-advanced-toggle").click();
      const saveIntent = page.getByRole("button", { name: "Save intent" });
      const save = () => Promise.all([
        page.waitForResponse((response) => response.request().method() === "PUT" && response.url().endsWith("/intent") && response.ok()),
        saveIntent.click(),
      ]);
      await toggle();
      await intent().fill("she waits");
      await save();
      await intent().fill("mine");
      await toggle();
      await page.getByTestId("generate-plugin-select").selectOption("generate.fake-blend");
      const generated = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith("/jobs") &&
        (request.postDataJSON() as { pluginId: string }).pluginId === "generate.fake-blend", { timeout: 20_000 });
      generated.catch(() => undefined); // reported where it is awaited
      const { release, sent } = await hold(PROMPTS);
      try {
        await prompt().fill("held back");
        await page.getByTestId("generate-btn").click();
        await sent;
        await toggle();
        await intent().fill("she waits");
        release();
        const { input } = (await generated).postDataJSON() as { input: { intent?: { description: string } } };
        assert.equal(input.intent?.description, "mine", "the job has the intent of the click");
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.equal((await gap()).intent?.description, "mine");
      assert.equal(await intent().inputValue(), "she waits", "the user's last input is not undone");
      await save(); // it is still a change that can be saved
      assert.equal((await gap()).intent?.description, "she waits");
      await saveIntent.and(page.locator(":disabled")).waitFor();
      await settleGapClassification(env); // no job is left for the next test
    });

    test("saved project: an intent saved while Evaluate waits for the prompt is not overwritten by the old one", async () => {
      await openFill();
      const intent = () => page.getByTestId("intent-card").locator("textarea").first();
      const toggle = () => page.getByTestId("fill-advanced-toggle").click();
      const saved = async () => (await gap()).intent?.description;
      const [cutA, cutB] = (await call(env.client.api.GET("/project"))).project.cuts;
      await call(env.client.api.POST("/jobs", { body: {
        pluginId: "generate.fake-blend", input: { cut_a: cutA!.src, cut_b: cutB!.src, count: 1 }, gap: [cutA!.id, cutB!.id], seed: 3,
      } }));
      await page.getByTestId("candidate-item").first().waitFor({ timeout: 15_000 });
      await toggle();
      await intent().fill("old intent");
      await toggle();
      await page.getByTestId("evaluate-plugin-select").selectOption("evaluate.fake-similarity");
      const evaluated = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith("/jobs") &&
        (request.postDataJSON() as { pluginId: string }).pluginId === "evaluate.fake-similarity", { timeout: 20_000 });
      evaluated.catch(() => undefined); // reported where it is awaited
      const { release, sent } = await hold(PROMPTS);
      try {
        await prompt().fill("held back");
        await page.getByTestId("evaluate-btn").click();
        await sent;
        await toggle();
        await intent().fill("new intent");
        await page.getByRole("button", { name: "Save intent" }).click();
        for (let i = 0; i < 100 && (await saved()) !== "new intent"; i += 1) await page.waitForTimeout(50);
        assert.equal(await saved(), "new intent", "saved while Evaluate waits");
        release();
        const { input } = (await evaluated).postDataJSON() as { input: { intent?: { description: string } } };
        assert.equal(input.intent?.description, "old intent", "the job has the intent of the click");
      } finally {
        await unrouteAndWait(page, release);
      }
      assert.equal(await saved(), "new intent", "the old intent is not written again");
      assert.equal(await intent().inputValue(), "new intent");
      await settleGapClassification(env); // no job is left for the next test
    });

    test("saved project: a length typed on while Save waits stays in its field and is saved", async () => {
      await page.getByTestId("workspace-timeline").click();
      await page.locator(".timeline-clip button").first().click();
      const frames = page.getByLabel("Duration in frames");
      await frames.fill("");
      await watchWrites(frames);
      const url = "**/timeline/items/*";
      const { release, sent } = await hold(url);
      const state = () => frames.evaluate((node: HTMLInputElement) => ({ text: node.value, focused: document.activeElement === node, writes: node.dataset["writes"] }));
      const lengths = async () => (await call(env.client.api.GET("/project"))).project.timeline.map((item) => item.durationFrames);
      try {
        await page.keyboard.type("4");
        await page.keyboard.press("Control+s");
        await sent;
        assert.deepEqual(await state(), { text: "4", focused: true, writes: "" });
        await page.keyboard.type("1");
        release();
        await says("saved", /^Saved\./);
        assert.deepEqual(await state(), { text: "41", focused: true, writes: "" }, "the same field, never rewritten");
        assert.equal((await lengths())[0], 41);
      } finally {
        await unrouteAndWait(page, release);
      }

      // A half-typed length is not taken away by Save, and not called saved.
      await frames.fill("");
      await page.keyboard.press("Control+s");
      await says("info", "Not applied yet, so not saved: a length on the timeline.");
      assert.equal(await frames.inputValue(), "");

      // Seconds keep their spelling under the cursor, and get two decimals once left.
      const seconds = page.getByLabel("Duration in seconds");
      await seconds.fill("1.5");
      await page.keyboard.press("Control+s");
      await says("saved", /^Saved\./);
      assert.equal(await seconds.inputValue(), "1.5");
      await seconds.blur();
      assert.equal(await seconds.inputValue(), "1.50");

      // A refused length stays, so Save can try it again.
      await page.route(url, (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
      }));
      try {
        await frames.fill("52");
        await page.keyboard.press("Control+s");
        await says("failed", "No space left on device");
        assert.equal(await frames.inputValue(), "52");
      } finally {
        await unrouteAndWait(page);
      }
      await page.keyboard.press("Control+s");
      await says("saved", /^Saved\./);
      assert.equal((await lengths())[0], 52);
    });

    test("saved project: an intent and an unsaved job result are named together, and the intent is not applied", async () => {
      // A job whose record could not be written, as the core lists it.
      const { a, b } = await gap().then((g) => ({ a: g.after, b: g.before }));
      const cuts = (await call(env.client.api.GET("/project"))).project.cuts;
      const job = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src, count: 1 }, gap: [a, b] },
      }));
      await page.waitForFunction(async () => document.querySelector("[data-testid=jobs-indicator]") !== null);
      await page.route("**/jobs", async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        const response = await fetchRoute(route);
        const list = (await response.json()) as { jobs: { id: string; saveError: string | null }[] };
        for (const j of list.jobs) if (j.id === job.id) j.saveError = "No space left on device";
        await route.fulfill({ response, json: list });
      });
      try {
        const deadline = Date.now() + 15_000;
        while ((await call(env.client.api.GET("/jobs"))).jobs.some((j) => j.state === "queued" || j.state === "running")) {
          assert.ok(Date.now() < deadline, "the job did not finish");
          await new Promise((r) => setTimeout(r, 50));
        }
        // Explicitly save Timeline before reloading and wait for useResumeView to restore it before switching to Fill.
        await reloadSettledWorkspace(env, page, "timeline");
        await page.getByTestId("jobs-unsaved").filter({ hasText: "1 not saved" }).waitFor();
        await page.keyboard.press("Control+S");
        await says("info", /^1 job result is not saved\. Open Jobs and choose Save results again\./);

        await page.getByTestId("workspace-fill").click();
        const intent = page.getByTestId("intent-card").locator("textarea").first();
        await intent.fill("she turns around");
        for (const save of [() => intent.press("Control+s"), () => page.getByTestId("save").click(), () => clickMenu("project.save")]) {
          await save();
          await says("info", /^Not applied yet, so not saved: the intent \(Save intent\)\. 1 job result is not saved\./);
          await page.getByTestId("dismiss-save-notice").click();
        }
        assert.ok(!JSON.stringify(await gap()).includes("she turns around"), "Save does not apply the intent");
      } finally {
        await unrouteAndWait(page);
      }
    });

    test("another project opened while Save waits: nothing is said about the old one", async () => {
      await openFill();
      const { release, sent } = await hold("**/gaps/*/*/prompt");
      try {
        await prompt().fill("for the old project");
        await prompt().press("Control+s");
        await sent;
        await says("info", "Saving…");
        const other = path.join(env.work, "ep01");
        await call(env.client.api.POST("/project/open", { body: { folder: other } }));
        await page.getByTestId("project-name").filter({ hasText: /^ep01$/ }).waitFor();
        await notice().waitFor({ state: "detached" });
        await commandsAre(["project.saveAs"]);
        release();
        await page.waitForTimeout(800); // the late answer (refused, 409) arrives
        assert.equal(await notice().count(), 0);
      } finally {
        await unrouteAndWait(page, release);
      }
    });
  });

  // ------------------------------------------------ Save on an Untitled project while something is typed
  describe(`Untitled: what is typed goes into the saved project (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let count = 0;
    afterEach(saveOnFailure(() => page, `save-untitled-typed (${name})`));
    before(async () => {
      env = await startEnv({ untitled: true });
      await writeImages(path.join(env.work, "images"), 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const driver = (command: "stub" | "click", value: string | null) => page.evaluate(([c, v]) => {
      const d = (globalThis as unknown as WithDriver).__komaDirectorMockDriver;
      if (c === "stub") d.stubSaveDialog(v!);
      else d.clickMenu(v!);
    }, [command, value] as const);
    const prompt = () => page.getByTestId("gap-prompt");
    const onDisk = (folder: string) => readFile(path.join(folder, "project.json"), "utf-8");
    /** A new untitled project with two cuts, its prompt showing in Fill, and the folder the dialog answers. */
    const start = async () => {
      count += 1;
      if (count > 1) {
        const { folder } = await call(env.client.api.POST("/project/untitled"));
        await page.waitForFunction(() => document.querySelector("[data-testid=project-name]")?.textContent === "Untitled");
        assert.ok(folder);
      }
      await call(env.client.api.POST("/cuts/import", { body: { folder: path.join(env.work, "images") } }));
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      // Close and New ask about the gap's classification while it runs, instead of going on.
      await settleShownGap(env, page);
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      await prompt().waitFor();
      const target = path.join(env.work, `typed-${count}`);
      await driver("stub", target);
      return { original: (await call(env.client.api.GET("/project"))).folder, target };
    };
    const savedAs = (target: string) => page.getByTestId("project-name").filter({ hasText: path.basename(target) }).waitFor({ timeout: 15_000 });

    test("a prompt being typed is on screen, in the copy and in the original, whatever way it is saved", async () => {
      const ways = {
        "Ctrl+S": () => page.keyboard.press("Control+s"),
        "menu Save": () => driver("click", "project.save"),
        "menu Save as": () => driver("click", "project.saveAs"),
        // The field is left first and saves itself: the copy waits for that request.
        "the button": () => page.getByTestId("save").click(),
      };
      for (const [way, save] of Object.entries(ways)) {
        const { original, target } = await start();
        await prompt().fill(`typed, then ${way}`);
        await save();
        await savedAs(target);
        assert.equal(await prompt().inputValue(), `typed, then ${way}`);
        assert.ok((await onDisk(target)).includes(`typed, then ${way}`), `the copy (${way})`);
        assert.ok((await onDisk(original)).includes(`typed, then ${way}`), `the original (${way})`);
      }
    });

    test("cancelling the dialog keeps the text and saves nothing; a failed save copies nothing and says why", async () => {
      const { original, target } = await start();
      await prompt().fill("not yet");
      await driver("stub", null);
      await page.keyboard.press("Control+s");
      await page.waitForTimeout(300); // long enough for a wrong save to go out
      assert.equal(await prompt().inputValue(), "not yet");
      assert.ok(!(await onDisk(original)).includes("not yet"));

      await driver("stub", target);
      await page.route("**/gaps/*/*/prompt", (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": env.origin },
        body: JSON.stringify({ error: { type: "ProjectWriteError", message: "No space left on device" } }),
      }));
      const refused = page.getByTestId("prompt-refused");
      try {
        await page.keyboard.press("Control+s");
        // Two alerts say so: Save's own answer, and the one that stays in Fill until the text is saved.
        // As a string "Not saved: …" would find both, whatever the case.
        await page.getByRole("alert").filter({ hasText: /^Not saved: No space left on device/ }).waitFor({ timeout: 10_000 });
        await refused.filter({ hasText: /^The prompt is not saved: No space left on device\. The text stays in its field\.$/ }).waitFor({ timeout: 10_000 });
        assert.equal(existsSync(target), false, "nothing was copied");
        assert.equal((await call(env.client.api.GET("/project"))).untitled, true);
        assert.equal(await prompt().inputValue(), "not yet");
      } finally {
        await unrouteAndWait(page);
      }
      await driver("stub", target); // the mock answers one dialog per stub
      await page.keyboard.press("Control+s");
      await savedAs(target);
      await refused.waitFor({ state: "detached", timeout: 10_000 });
      assert.ok((await onDisk(target)).includes("not yet"));
    });

    test("text typed while the prompt is saved is copied too; text typed during the copy stays in its field", async () => {
      const { target } = await start();
      const held = (url: string) => {
        let release!: () => void;
        const gate = new Promise<void>((resolve) => (release = resolve));
        const asked = page.waitForRequest(url, { timeout: 10_000 });
        return page.route(url, async (route) => {
          await gate;
          await route.continue();
        }).then(() => ({ release, asked }));
      };
      const saving = await held("**/gaps/*/*/prompt");
      const copying = await held("**/project/save-as");
      try {
        await prompt().fill("one");
        await page.keyboard.press("Control+s");
        await saving.asked;
        assert.equal(existsSync(target), false);
        await page.keyboard.type(" two");
        saving.release();
        await copying.asked;
        await page.keyboard.type(" three");
        copying.release();
        await savedAs(target);
        assert.ok((await onDisk(target)).includes('"one two"'));
        assert.equal(await prompt().inputValue(), "one two three");
        assert.equal(await prompt().evaluate((node) => document.activeElement === node), true, "the field was not replaced");
      } finally {
        await unrouteAndWait(page, [saving.release, copying.release]);
      }
      await page.keyboard.press("Control+s");
      await page.locator("[data-testid=save-notice][data-kind=saved]").waitFor({ timeout: 10_000 });
      assert.ok((await onDisk(target)).includes('"one two three"'));
    });

    test("another project opened while Fill shows a typed prompt has its own text", async () => {
      const { target } = await start();
      await prompt().fill("of the first project");
      await page.keyboard.press("Control+s");
      await savedAs(target);
      await start();
      await prompt().fill("of the second project");
      // Opened from outside with Fill still showing: nothing leaves the field or the workspace first.
      await call(env.client.api.POST("/project/open", { body: { folder: target } }));
      await savedAs(target);
      await page.getByTestId("fill-workspace").waitFor();
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      assert.equal(await prompt().inputValue(), "of the first project");
    });

    const question = () => page.getByTestId("close-untitled");
    const intent = () => page.getByTestId("intent-card").locator("textarea").first();
    /** What Save as says when something on screen is not in the copy. */
    const copiedWithout = async (left: string) => {
      const notice = page.locator("[data-testid=save-notice][data-kind=info]");
      await notice.filter({ hasText: `The project was saved to its new folder. Not applied yet, so not saved: ${left}.` }).waitFor({ timeout: 10_000 });
    };

    test("an intent that is not applied, or a half-typed length, is named after Save as, not applied", async () => {
      const { target } = await start();
      await page.getByTestId("fill-advanced-toggle").click();
      await intent().fill("she turns around");
      await page.keyboard.press("Control+s");
      await savedAs(target);
      await copiedWithout("the intent (Save intent)");
      assert.ok(!(await onDisk(target)).includes("she turns around"));
      assert.equal(await intent().inputValue(), "she turns around");

      const next = await start();
      await page.getByTestId("workspace-timeline").click();
      await page.locator(".timeline-clip button").first().click();
      await page.getByLabel("Duration in frames").fill("");
      await page.keyboard.press("Control+s");
      await savedAs(next.target);
      await copiedWithout("a length on the timeline");
    });

    for (const [command, button] of [["Close", "Close"], ["New", "New…"]] as const) {
      const ask = async () => {
        await page.getByRole("button", { name: button, exact: true }).click();
      };
      /**
       * Does `act`, with which the command goes through, and waits for its end. A new project is named Untitled like
       * the last one, but starts empty.
       */
      const goesThrough = async (act: () => Promise<void>) => {
        await projectSwitch(page, command === "Close" ? "close" : "untitled", act);
        if (command === "Close") return page.getByTestId("no-project").waitFor({ timeout: 10_000 });
        await page.waitForFunction(() => document.querySelector("[data-testid=project-name]")?.textContent === "Untitled" &&
          document.querySelectorAll("[data-testid=gap-select]").length === 0, undefined, { timeout: 10_000 });
      };

      test(`${command}, then Save as…: stops with the saved project open while an intent is not applied`, async () => {
        const { target } = await start();
        await page.getByTestId("fill-advanced-toggle").click();
        await intent().fill("she turns around");
        await ask();
        await question().getByRole("button", { name: "Save as…" }).click();
        await savedAs(target);
        await copiedWithout("the intent (Save intent)");
        const now = await call(env.client.api.GET("/project"));
        assert.deepEqual([now.folder, now.untitled], [target, false], "the saved project stays open");
        assert.equal(await intent().inputValue(), "she turns around");
        // Asked again after reading it: the intent is given up, without another question or stop.
        await page.getByTestId("save-notice").filter({ hasText: "Do it again to leave without saving it." }).waitFor();
        await page.waitForTimeout(1_100);
        await goesThrough(ask);
        assert.equal(await question().count(), 0);
        assert.equal(await page.getByTestId("save-notice").count(), 0, "the notice goes with its project");
      });

      test(`${command}, then Save as…: stops for text typed during the copy; goes on when nothing is left`, async () => {
        const { target } = await start();
        let release!: () => void;
        const gate = new Promise<void>((resolve) => (release = resolve));
        await page.route("**/project/save-as", async (route) => {
          await gate;
          await route.continue();
        });
        try {
          const copying = page.waitForRequest("**/project/save-as");
          await prompt().fill("before");
          await ask();
          await question().getByRole("button", { name: "Save as…" }).click();
          await copying;
          await prompt().fill("before and during");
          release();
          await savedAs(target);
          await copiedWithout("a gap prompt (Save prompt)");
          assert.equal(await prompt().inputValue(), "before and during");
          assert.equal((await call(env.client.api.GET("/project"))).folder, target);
        } finally {
          await unrouteAndWait(page, release);
        }

        const next = await start();
        await prompt().fill("all of it");
        await ask();
        await goesThrough(() => question().getByRole("button", { name: "Save as…" }).click());
        assert.ok((await onDisk(next.target)).includes("all of it"));
        assert.equal(await page.getByTestId("save-notice").count(), 0);
      });
    }

    test("a typed length is copied too", async () => {
      const { original, target } = await start();
      await page.getByTestId("workspace-timeline").click();
      await page.locator(".timeline-clip button").first().click();
      const frames = page.getByLabel("Duration in frames");
      await frames.fill("37");
      await page.keyboard.press("Control+s");
      await savedAs(target);
      assert.equal(await frames.inputValue(), "37");
      for (const folder of [target, original]) assert.match(await onDisk(folder), /"durationFrames": ?37/);
    });
  });
}
