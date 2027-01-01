// Undo and Redo of removed cuts and of their order in the Grid (#121), in Chromium and WebKit with the mock shell:
// keys, the Edit menu, the notice, several steps, a text field with the focus, and changes in between. What comes
// back is compared as a whole project.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, beforeEach, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type Driver = { clickMenu(command: string, opening?: string): void; readonly disabledMenu: readonly string[] };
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

    test("several steps go back and forth with the keys", async () => {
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

    /** Counts what the page sends to the core for Undo and Redo from here on. */
    const sentSteps = () => {
      const sent: string[] = [];
      page.on("request", (request) => {
        const step = /\/cuts\/(undo|redo)$/.exec(new URL(request.url()).pathname)?.[1];
        if (step && request.method() === "POST") sent.push(step);
      });
      return sent;
    };
    /** Waits until the page says that it did not send a step. */
    const notSent = (command: string) =>
      page.waitForEvent("console", { predicate: (message) => message.text().includes(`${command} of the cuts not sent`), timeout: 10_000 });

    test("the very first removal: an Undo pressed while it is on its way waits for it", async () => {
      const start = await project();
      const sent = sentSteps();
      const held = await hold("**/cuts/delete");
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent;
      await page.keyboard.press("Control+z");
      await page.waitForTimeout(200);
      assert.deepEqual(sent, [], "the Undo waits");
      held.release();
      await page.getByTestId("cut-grid-status").filter({ hasText: "Undone: 1 cut is back." }).waitFor({ timeout: 10_000 });
      await projectIs(start, "after the Undo");
      assert.deepEqual(sent, ["undo"]);
    });

    test("a Redo pressed while the Undo before it is on its way waits for it", async () => {
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      const removed = await project();
      const sent = sentSteps();
      const held = await hold("**/cuts/undo");
      await page.keyboard.press("Control+z");
      await held.sent;
      await page.keyboard.press("Control+y");
      held.release();
      await page.getByTestId("cut-grid-status").filter({ hasText: "Done again: 1 cut is removed." }).waitFor({ timeout: 10_000 });
      await projectIs(removed, "after the Redo");
      assert.deepEqual(sent, ["undo", "redo"]);
    });

    test("presses while an Undo is on its way are one step each, in their order", async () => {
      const start = await project();
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      const moved = await project();
      await cell(1).click();
      await page.keyboard.press("Delete");
      await count(4);
      const sent = sentSteps();
      const held = await hold("**/cuts/undo");
      await page.keyboard.press("Control+z");
      await held.sent;
      await page.keyboard.press("Control+z");
      await page.keyboard.press("Control+Shift+z");
      held.release();
      await page.getByTestId("cut-grid-status").filter({ hasText: "Done again: the new order of the cuts." }).waitFor({ timeout: 10_000 });
      await projectIs(moved, "after two times Undo and a Redo");
      assert.deepEqual(sent, ["undo", "undo", "redo"]);
      await page.keyboard.press("Control+z");
      await projectIs(start, "and one more Undo");
    });

    test("when the request it waits for fails, an Undo or Redo does nothing", async () => {
      const sent = sentSteps();
      let held = await hold("**/cuts/delete");
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent;
      let dropped = notSent("undo");
      await page.keyboard.press("Control+z");
      held.fail();
      await dropped;
      assert.deepEqual(sent, []);

      // With a step on both sides: neither a Redo nor a second Undo may act after an Undo that failed.
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      await cell(1).click();
      await page.keyboard.press("Delete");
      await count(4);
      await page.keyboard.press("Control+z");
      await count(5);
      await menuOff([]);
      const now = await project();
      for (const [key, command] of [["Control+y", "redo"], ["Control+z", "undo"]] as const) {
        sent.length = 0;
        held = await hold("**/cuts/undo");
        await page.keyboard.press("Control+z");
        await held.sent;
        dropped = notSent(command);
        await page.keyboard.press(key);
        held.fail();
        await dropped;
        assert.deepEqual(sent, ["undo"], `${command} after the failed Undo`);
        assert.deepEqual(await project(), now);
      }
      await page.keyboard.press("Control+y"); // a new press acts again
      await count(4);
    });

    test("the notice undoes its own removal only, however often its Undo is clicked", async () => {
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      const moved = await project();
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      const button = page.getByTestId("removal-undo");
      const sent = sentSteps();
      let held = await hold("**/cuts/undo");
      // Twice before the page is drawn again, as a fast double click can.
      await button.evaluate((el) => {
        (el as HTMLButtonElement).click();
        (el as HTMLButtonElement).click();
      });
      await held.sent;
      assert.equal(await button.isDisabled(), true, "it is used");
      // One that fails can be tried again.
      held.fail();
      await problem("");
      await page.waitForFunction(() => document.querySelector<HTMLButtonElement>("[data-testid=removal-undo]")?.disabled === false, undefined, { timeout: 10_000 });
      assert.deepEqual(sent, ["undo"]);

      held = await hold("**/cuts/undo");
      const second = notSent("undo");
      await button.evaluate((el) => {
        (el as HTMLButtonElement).click();
        (el as HTMLButtonElement).click();
      });
      await held.sent;
      held.release();
      await second;
      await notice().waitFor({ state: "detached" });
      await projectIs(moved, "the move before the removal stays");
      assert.deepEqual(sent, ["undo", "undo"], "the failed one and the one that ran");
    });

    test("an Edit command of the menu for another opening is not run, and says so", async () => {
      const opening = (await call(env.client.api.GET("/project"))).opening;
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      const removed = await project();
      const sent = sentSteps();
      const menu = (command: string, of: string) =>
        page.evaluate(([c, o]) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu(c!, o), [command, of]);
      const says = (text: string) => page.getByTestId("command-not-run").filter({ hasText: text }).waitFor({ timeout: 10_000 });
      await menu("edit.undo", "previous-opening");
      await says("Undo did not run: the open project had just changed.");
      await menu("edit.undo", opening);
      await count(5);
      await menuOff(["edit.undo"]);
      await menu("edit.redo", "previous-opening");
      await says("Redo did not run: the open project had just changed.");
      await menu("edit.redo", opening);
      await count(4);
      await projectIs(removed, "after the two that were meant for it");
      assert.deepEqual(sent, ["undo", "redo"]);
    });

    test("while the page still reads the project, the Edit menu undoes the text of a field", async () => {
      const opening = (await call(env.client.api.GET("/project"))).opening;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      releasers.push(release);
      // A page of its own: a reload could be held back, because the other page may still save which workspace it shows.
      page = await page.context().newPage();
      await page.addInitScript((core) => {
        (globalThis as { __komaDirectorMock?: unknown }).__komaDirectorMock = { core };
      }, env.client.endpoint);
      await page.route("**/project", async (route) => {
        await gate;
        await route.continue();
      });
      await page.goto(`${env.origin}/`);
      await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor();
      await page.evaluate(() => {
        const field = document.createElement("input");
        field.id = "typed";
        document.body.append(field);
        field.focus();
      });
      await menuOff([]);
      await page.keyboard.insertText("abc");
      await page.evaluate((o) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.clickMenu("edit.undo", o), opening);
      await page.waitForFunction(() => document.querySelector<HTMLInputElement>("#typed")?.value === "", undefined, { timeout: 10_000 });
      assert.equal(await page.getByTestId("command-not-run").count(), 0);
      assert.equal(await page.getByTestId("cut-count").count(), 0, "the project was not read before");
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
