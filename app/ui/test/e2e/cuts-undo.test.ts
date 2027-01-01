// Undo and Redo of removed cuts and of their order in the Grid (#121), in Chromium and WebKit with the mock shell:
// keys, the Edit menu, the notice, several steps, a text field with the focus, and changes in between. What comes
// back is compared as a whole project.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, beforeEach, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type Driver = { clickMenu(command: string): void; readonly disabledMenu: readonly string[] };
type WithDriver = { __komaDirectorMockDriver: Driver };

for (const name of browserNames) {
  describe(`undo of the cuts (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let images: string[];
    let projects = 0;
    let questions: string[];
    const releasers: (() => void)[] = [];
    afterEach(saveOnFailure(() => page, `cuts-undo (${name})`));

    before(async () => {
      env = await startEnv();
      images = await writeImages(path.join(env.work, "images"), 6);
      browser = await BROWSERS[name]!.launch();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });
    beforeEach(async () => {
      await call(env.client.api.POST("/jobs/resume"));
      projects += 1;
      const folder = path.join(env.work, `proj${projects}`);
      await call(env.client.api.POST("/project/create", { body: { folder } }));
      await call(env.client.api.POST("/cuts/import", { body: { files: images.slice(0, 5) } }));
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", {
        params: { path: { after: "c002", before: "c003" } }, body: { text: "she turns", negative: "text" },
      }));
      await call(env.client.api.POST("/timeline/build", { body: { folder } }));
      page = await openUi(browser, env);
      await settleShownGap(env, page); // Fill classifies the gap it shows: before the tests compare projects
      questions = [];
      page.on("dialog", (dialog) => {
        questions.push(dialog.message());
        void dialog.dismiss();
      });
      await page.getByTestId("workspace-arrange").click();
      await count(5);
    });
    afterEach(async () => {
      await unrouteAndWait(page, releasers.splice(0));
      await page?.context().close();
      assert.deepEqual(questions, [], "no question is asked");
    });

    const cell = (index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);
    const count = (n: number) => page.getByTestId("cut-count").filter({ hasText: `${n} cuts` }).waitFor();
    const project = async () => (await call(env.client.api.GET("/project"))).project;
    /** Waits until the core's whole project is `expected`. */
    const projectIs = async (expected: Awaited<ReturnType<typeof project>>, what: string) => {
      const deadline = Date.now() + 10_000;
      for (;;) {
        const now = await project();
        if (JSON.stringify(now) === JSON.stringify(expected)) return;
        if (Date.now() > deadline) assert.deepEqual(now, expected, what);
        await new Promise((r) => setTimeout(r, 50));
      }
    };
    /** Waits until the page shows the cuts in this order and the core has saved it (a move is shown before). */
    const shown = async (ids: string[]) => {
      await page.waitForFunction((want) => [...document.querySelectorAll("[data-testid=cut-cell]")]
        .sort((a, b) => Number(a.getAttribute("data-index")) - Number(b.getAttribute("data-index")))
        .map((el) => el.getAttribute("data-cut-id")).join() === want, ids.join(), { timeout: 10_000 });
      const deadline = Date.now() + 10_000;
      while ((await project()).cuts.map((cut) => cut.id).join() !== ids.join()) {
        assert.ok(Date.now() < deadline, `the core never had the order ${ids.join()}`);
        await new Promise((r) => setTimeout(r, 50));
      }
    };
    const clickMenu = (command: string) =>
      page.evaluate((c) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c), command);
    /** Waits until exactly these entries of the Edit menu are off. */
    const menuOff = (items: string[]) =>
      page.waitForFunction(
        (want) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.disabledMenu.filter((id) => id.startsWith("edit.")).join() === want,
        items.join(), { timeout: 10_000 });
    const notice = () => page.getByTestId("removal-notice");
    const problem = (text: string) => page.locator("p.error.banner").filter({ hasText: text }).waitFor({ timeout: 10_000 });
    /** Holds the next request to `url`; `release` lets the core have it, `fail` breaks it. */
    const hold = async (url: string) => {
      let settle!: (fail: boolean) => void;
      const gate = new Promise<boolean>((resolve) => (settle = resolve));
      let reached!: () => void;
      const sent = new Promise<void>((resolve) => (reached = resolve));
      releasers.push(() => settle(false));
      await page.route(url, async (route) => {
        reached();
        await ((await gate) ? route.abort() : route.continue());
      }, { times: 1 });
      return { sent, release: () => settle(false), fail: () => settle(true) };
    };

    test("a removal asks nothing; the notice's Undo brings all of it back and selects it", async () => {
      const start = await project();
      await cell(1).click();
      await cell(2).click({ modifiers: ["Shift"] });
      await page.keyboard.press("Delete");
      await count(3);
      await notice().filter({ hasText: "Removed 2 cuts" }).waitFor();
      await page.getByTestId("removal-undo").click();
      await count(5);
      await projectIs(start, "after Undo");
      await notice().waitFor({ state: "detached" });
      await page.getByTestId("selected-panel").filter({ hasText: "2 cuts selected" }).waitFor();
      await page.getByTestId("cut-grid-status").filter({ hasText: "Undone: 2 cuts are back." }).waitFor();
    });

    test("a dismissed notice stays away, and the keys still undo", async () => {
      const start = await project();
      await cell(0).click();
      await page.getByTestId("delete").click();
      await notice().filter({ hasText: "Removed 1 cut" }).waitFor();
      await page.getByTestId("removal-dismiss").click();
      await notice().waitFor({ state: "detached" });
      await page.keyboard.press("Control+z");
      await projectIs(start, "after Ctrl+Z");
    });

    test("several steps go back and forth with the keys, also pressed faster than the core answers", async () => {
      const states = [await project()];
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      states.push(await project());
      await cell(1).click();
      await page.keyboard.press("Delete");
      await count(4);
      states.push(await project());
      await cell(0).click();
      await page.keyboard.press("Alt+ArrowRight");
      await shown(["c004", "c002", "c005", "c001"]);
      states.push(await project());
      for (let i = 0; i < 3; i++) await page.keyboard.press("Control+z");
      await shown(["c001", "c002", "c003", "c004", "c005"]);
      await projectIs(states[0]!, "after three times Ctrl+Z");
      await page.keyboard.press("Control+z"); // nothing is left
      await page.keyboard.press("Control+y");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      await projectIs(states[1]!, "after Ctrl+Y");
      await page.keyboard.press("Control+Shift+z");
      await page.keyboard.press("Control+Shift+z");
      await shown(["c004", "c002", "c005", "c001"]);
      await projectIs(states[3]!, "after Ctrl+Shift+Z twice");
    });

    test("in a text field the keys and the menu undo its text, never the cuts", async () => {
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      await menuOff(["edit.redo"]);
      const removed = await project();
      await page.keyboard.press("Control+,");
      const field = page.getByTestId("settings-dialog").locator("#comfyui-url");
      await field.click();
      await menuOff([]);
      const typed = async (text: string) => {
        const deadline = Date.now() + 5_000;
        while ((await field.inputValue()) !== text) {
          assert.ok(Date.now() < deadline, `the field holds ${await field.inputValue()}, not ${text}`);
          await new Promise((r) => setTimeout(r, 50));
        }
      };
      await page.keyboard.insertText("abc"); // one input, so one undo step
      await clickMenu("edit.undo");
      await typed("");
      await clickMenu("edit.redo");
      await typed("abc");
      await page.keyboard.press("Control+z");
      await typed("");
      // In the dialog but not in a field: the Grid behind it is not meant.
      await page.getByTestId("settings-dialog").locator("button").first().focus();
      await page.keyboard.press("Control+z");
      await clickMenu("edit.undo");
      await page.keyboard.press("Escape");
      assert.deepEqual(await project(), removed);
      await page.keyboard.press("Control+z");
      await count(5);
    });

    // A press on a button takes the focus from a field before the button is let go. Were the page drawn in between, with
    // whatever waits to be drawn, the button could move away under the pointer and the click would be lost.
    test("leaving a text field tells the menu but draws nothing", async () => {
      await page.evaluate(() => {
        const field = document.createElement("input");
        field.id = "typed";
        document.body.append(field);
        field.focus();
      });
      await menuOff([]);
      const drawn = await page.evaluate(async () => {
        const body = () => document.querySelector("#comfyui-url") !== null;
        if (body()) throw new Error("the settings are drawn before they are opened");
        // Opening the settings leaves something to draw, and the dialog takes the focus.
        (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu("app.settings");
        if (document.activeElement?.id === "typed") throw new Error("the field kept the focus");
        for (let i = 0; i < 50; i += 1) await Promise.resolve();
        return body();
      });
      assert.equal(drawn, false, "the settings were drawn because the focus moved");
      await page.locator("#comfyui-url").waitFor();
      await menuOff(["edit.undo", "edit.redo"]);
    });

    test("the Edit menu follows the Grid and runs the steps", async () => {
      const start = await project();
      await menuOff(["edit.undo", "edit.redo"]);
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      await menuOff(["edit.redo"]);
      await clickMenu("edit.undo");
      await projectIs(start, "after Undo in the menu");
      await menuOff(["edit.undo"]);
      await clickMenu("edit.redo");
      await count(4);
      await menuOff(["edit.redo"]);
      await page.getByTestId("workspace-timeline").click();
      await menuOff(["edit.undo", "edit.redo"]);
      await page.keyboard.press("Control+z");
      await page.getByTestId("workspace-arrange").click();
      await menuOff(["edit.redo"]);
      await count(4);
    });

    test("an Undo asked for while a removal is on its way takes back that removal", async () => {
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      const moved = await project();
      const held = await hold("**/cuts/delete");
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent;
      await page.keyboard.press("Control+z");
      held.release();
      await page.getByTestId("cut-grid-status").filter({ hasText: "Undone: 1 cut is back." }).waitFor();
      await projectIs(moved, "the move stays");
    });

    test("when that removal fails, the Undo does not take back the change before it", async () => {
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      const moved = await project();
      const held = await hold("**/cuts/delete");
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent;
      const notSent = page.waitForEvent("console", (message) => message.text().includes("undo of the cuts not sent"));
      await page.keyboard.press("Control+z");
      held.fail();
      await notSent;
      assert.deepEqual(await project(), moved);
    });

    test("other work in between stays; cuts that came in between are a reason not to undo", async () => {
      await cell(2).click();
      await page.keyboard.press("Delete");
      await count(4);
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", {
        params: { path: { after: "c001", before: "c002" } }, body: { text: "typed meanwhile" },
      }));
      const added = await call(env.client.api.POST("/cuts/import", { body: { files: [images[5]!] } }));
      await count(5);
      await menuOff(["edit.undo", "edit.redo"]);
      await notice().waitFor({ state: "detached" });
      const before = await project();
      await page.keyboard.press("Control+z");
      await problem("cuts were added or removed since");
      assert.deepEqual(await project(), before);

      await call(env.client.api.POST("/cuts/import/undo", { body: { ids: added.cuts.map((cut) => cut.id), restoreBlank: false } }));
      await menuOff(["edit.redo"]);
      await page.keyboard.press("Control+z");
      await shown(["c001", "c002", "c003", "c004", "c005"]);
      const texts = (await project()).gaps.map((gap) => `${gap.after}-${gap.before}: ${gap.prompt.text}`);
      assert.ok(texts.includes("c001-c002: typed meanwhile") && texts.includes("c002-c003: she turns"), texts.join("; "));
      assert.equal(await page.locator("p.error.banner").count(), 0, "the reason goes with the state it was about");
    });

    test("a removal beside an unfinished job names the job and how to go on", async () => {
      await call(env.client.api.POST("/jobs/pause"));
      const cuts = (await project()).cuts;
      await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src }, gap: ["c001", "c002"] },
      }));
      await cell(1).click();
      await page.keyboard.press("Delete");
      await problem("gap c001→c002");
      await problem("cancel it in Jobs");
      await count(5);
    });
  });
}
