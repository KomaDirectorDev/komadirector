// Undo and Redo of removed cuts and of their order in the Grid (#121), in Chromium and WebKit with the mock shell:
// keys, the Edit menu, the notice, several steps, a text field with the focus, and changes in between. What comes
// back is compared as a whole project.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, beforeEach, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, fetchRoute, openUi, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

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
    /** Waits until the page has drawn the answer of a change: the core's event can show the cuts before, and until then a press does nothing. */
    const answered = menuOff;
    /** Holds the next request to `url`; `sent` waits for it, `release` lets the core have it, `fail` breaks it. */
    const hold = async (url: string) => {
      let settle!: (fail: boolean) => void;
      const gate = new Promise<boolean>((resolve) => (settle = resolve));
      let reached!: () => void;
      const request = new Promise<void>((resolve) => (reached = resolve));
      releasers.push(() => settle(false));
      await page.route(url, async (route) => {
        reached();
        await ((await gate) ? route.abort() : route.continue());
      }, { times: 1 });
      const sent = async () => {
        let timer: ReturnType<typeof setTimeout> | undefined;
        const late = new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new Error(`the page sent no request to ${url} within 10 s`)), 10_000);
        });
        await Promise.race([request, late]).finally(() => clearTimeout(timer));
      };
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
      // Held, so that the menu is seen off during the move: the new order is drawn before its answer.
      const held = await hold("**/cuts/move");
      await page.keyboard.press("Alt+ArrowRight");
      await held.sent();
      await menuOff(["edit.undo", "edit.redo"]);
      held.release();
      await shown(["c004", "c002", "c005", "c001"]);
      states.push(await project());
      await menuOff(["edit.redo"]);
      await page.keyboard.press("Control+z");
      await shown(["c002", "c004", "c005", "c001"]);
      await menuOff([]);
      await page.keyboard.press("Control+z");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      await menuOff([]);
      await page.keyboard.press("Control+z");
      await shown(["c001", "c002", "c003", "c004", "c005"]);
      await projectIs(states[0]!, "after three times Ctrl+Z");
      await menuOff(["edit.undo"]);
      await page.keyboard.press("Control+z"); // nothing is left
      await page.keyboard.press("Control+y");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      await projectIs(states[1]!, "after Ctrl+Y");
      await menuOff([]);
      await page.keyboard.press("Control+Shift+z");
      await shown(["c002", "c004", "c005", "c001"]);
      await menuOff([]);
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

    /** Counts what the page sends to the core for Undo and Redo from here on. */
    const sentSteps = () => {
      const sent: string[] = [];
      page.on("request", (request) => {
        const step = /\/cuts\/(undo|redo)$/.exec(new URL(request.url()).pathname)?.[1];
        if (step && request.method() === "POST") sent.push(step);
      });
      return sent;
    };
    /** Waits until the page says that it did nothing for a press. */
    const ignored = (command: string) =>
      page.waitForEvent("console", { predicate: (message) => message.text().includes(`${command} of the cuts not sent`), timeout: 10_000 });
    /** Asks for `command` with its key or in the menu, and waits until the page says that it did nothing. */
    const pressInVain = async (command: "undo" | "redo", by: "key" | "menu" = "key") => {
      const said = ignored(command);
      await (by === "menu" ? clickMenu(`edit.${command}`) : page.keyboard.press(command === "undo" ? "Control+z" : "Control+y"));
      await said;
    };
    /** Long enough for a press that waited to go out after the answer that is shown now. */
    const settled = () => page.waitForTimeout(300);

    test("while a removal is on its way, Undo does nothing, also later in another workspace", async () => {
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      await menuOff(["edit.redo"]);
      const sent = sentSteps();
      const held = await hold("**/cuts/delete");
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent();
      await menuOff(["edit.undo", "edit.redo"]);
      await pressInVain("undo");
      await pressInVain("undo", "menu");
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      held.release();
      await page.getByTestId("workspace-arrange").click();
      await count(4);
      await menuOff(["edit.redo"]);
      await settled();
      assert.deepEqual(sent, []);
      assert.equal((await project()).cuts.length, 4);
      await page.keyboard.press("Control+z"); // a new press acts
      await count(5);
      assert.deepEqual(sent, ["undo"]);
    });

    test("while an Undo is on its way, Undo and Redo do nothing, also later in another workspace", async () => {
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      await cell(1).click();
      await page.keyboard.press("Delete");
      await count(4);
      await answered(["edit.redo"]);
      const sent = sentSteps();
      const held = await hold("**/cuts/undo");
      await page.keyboard.press("Control+z");
      await held.sent();
      for (const by of ["key", "menu"] as const) {
        await pressInVain("redo", by);
        await pressInVain("undo", by);
      }
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      held.release();
      await page.getByTestId("workspace-arrange").click();
      await count(5); // the Undo that was sent is done
      await settled();
      assert.deepEqual(sent, ["undo"]);
      await shown(["c002", "c003", "c004", "c005", "c001"]);
    });

    test("a press that did nothing never takes back a change from outside", async () => {
      const held = await hold("**/cuts/delete");
      const sent = sentSteps();
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent();
      await pressInVain("undo");
      const ids = ["c005", "c004", "c003", "c002", "c001"];
      await call(env.client.api.PUT("/cuts/order", { body: { order: ids } }));
      held.release();
      await shown(ids.slice(0, 4));
      await settled();
      await shown(ids.slice(0, 4));
      assert.deepEqual(sent, []);
    });

    test("after a removal or an Undo that failed, the next press acts on the step that is shown", async () => {
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
      const moved = await project();
      const sent = sentSteps();
      let held = await hold("**/cuts/delete");
      await cell(0).click();
      await page.keyboard.press("Delete");
      await held.sent();
      await pressInVain("undo");
      held.fail();
      await menuOff(["edit.redo"]);
      await settled();
      assert.deepEqual(sent, []);
      assert.deepEqual(await project(), moved);

      held = await hold("**/cuts/undo");
      await page.keyboard.press("Control+z");
      await held.sent();
      await pressInVain("undo");
      held.fail();
      await problem("");
      await menuOff(["edit.redo"]);
      await settled();
      assert.deepEqual(sent, ["undo"]);
      await page.keyboard.press("Control+z");
      await shown(["c001", "c002", "c003", "c004", "c005"]);
    });

    test("fast moves reach the core one after the other, and Undo does nothing until the last is over", async () => {
      const start = await project();
      const moves: number[] = [];
      page.on("request", (request) => {
        if (request.url().endsWith("/cuts/move")) moves.push((request.postDataJSON() as { index: number }).index);
      });
      const sent = sentSteps();
      const first = await hold("**/cuts/move");
      const drawn = (id: string) => page.locator(`[data-testid=cut-cell][data-index="0"][data-cut-id="${id}"]`).waitFor();
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await first.sent();
      await drawn("c002");
      await page.keyboard.press("Alt+Home");
      await drawn("c001");
      await settled();
      assert.deepEqual(moves, [5], "the second move waits");
      await pressInVain("undo");
      const second = await hold("**/cuts/move");
      first.release();
      await second.sent();
      await pressInVain("undo");
      second.release();
      await menuOff(["edit.redo"]);
      assert.deepEqual(moves, [5, 0]);
      await shown(["c001", "c002", "c003", "c004", "c005"]);
      await projectIs(start, "the last move counts");
      assert.deepEqual(sent, []);
      await page.keyboard.press("Control+z");
      await shown(["c002", "c003", "c004", "c005", "c001"]);
    });

    test("the late answer of a removal leaves the notice of the removal after it", async () => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      releasers.push(release);
      await page.route("**/cuts/delete", async (route) => {
        const response = await fetchRoute(route); // the core has done it; only the answer is late
        await gate;
        await route.fulfill({ response });
      }, { times: 1 });
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4); // told by the core's event
      await cell(0).click();
      await cell(1).click({ modifiers: ["Shift"] });
      await page.keyboard.press("Delete");
      await settled();
      release();
      await count(2);
      await settled();
      await notice().filter({ hasText: "Removed 2 cuts" }).waitFor({ timeout: 10_000 });
      await page.getByTestId("removal-undo").click();
      await count(4);
    });

    test("a press between the answer and its drawing never asks for a step that is over", async () => {
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      await menuOff(["edit.redo"]);
      const refused: number[] = [];
      page.on("response", (response) => {
        if (response.url().endsWith("/cuts/undo") && !response.ok()) refused.push(response.status());
      });
      await cell(0).click();
      // Move the first cut to the end and press Ctrl+Z in every turn of the page until the order is back.
      const presses = await page.evaluate(async () => {
        const order = () => [...document.querySelectorAll("[data-testid=cut-cell]")]
          .sort((a, b) => Number(a.getAttribute("data-index")) - Number(b.getAttribute("data-index")))
          .map((el) => el.getAttribute("data-cut-id")).join();
        const press = (init: KeyboardEventInit) =>
          document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init }));
        const turn = new MessageChannel();
        const next = () => new Promise<void>((resolve) => {
          turn.port1.onmessage = () => resolve();
          turn.port2.postMessage(null);
        });
        const before = order();
        const end = Date.now() + 10_000;
        press({ key: "End", code: "End", altKey: true });
        while (order() === before) {
          if (Date.now() > end) throw new Error("the cut did not move");
          await next();
        }
        let count = 0;
        while (order() !== before) {
          if (Date.now() > end) throw new Error("no press undid the move");
          press({ key: "z", code: "KeyZ", ctrlKey: true });
          count += 1;
          await next();
        }
        return count;
      });
      assert.ok(presses > 1, "some presses came before the answer was drawn");
      assert.deepEqual(refused, []);
      assert.equal(await page.locator("p.error.banner").count(), 0);
    });

    test("two clicks on the notice's Undo are one step, and a failed one can be tried again", async () => {
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      const removedOne = await project();
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(3);
      const button = page.getByTestId("removal-undo");
      // Twice before the page is drawn again, as a fast double click can.
      const twice = () => button.evaluate((el) => {
        (el as HTMLButtonElement).click();
        (el as HTMLButtonElement).click();
      });
      const sent = sentSteps();
      let held = await hold("**/cuts/undo");
      await twice();
      await held.sent();
      assert.equal(await button.isDisabled(), true, "it is used");
      held.fail();
      await problem("");
      await page.waitForFunction(() => document.querySelector<HTMLButtonElement>("[data-testid=removal-undo]")?.disabled === false, undefined, { timeout: 10_000 });
      assert.deepEqual(sent, ["undo"]);

      held = await hold("**/cuts/undo");
      await twice();
      await held.sent();
      held.release();
      await count(4);
      await settled();
      await projectIs(removedOne, "the removal before it stays");
      assert.deepEqual(sent, ["undo", "undo"], "the failed one and the one that ran");
    });

    test("after the notice's Undo no notice of an older removal comes; the key still undoes that one", async () => {
      const start = await project();
      for (const left of [4, 3]) {
        await cell(0).click();
        await page.keyboard.press("Delete");
        await count(left);
      }
      await page.getByTestId("removal-undo").click();
      await count(4);
      await answered([]);
      await settled();
      assert.equal(await notice().count(), 0);
      await page.keyboard.press("Control+z");
      await count(5);
      await answered(["edit.undo"]);
      await projectIs(start, "after Ctrl+Z");
      assert.equal(await notice().count(), 0);
      await page.keyboard.press("Control+y");
      await count(4);
      await settled();
      assert.equal(await notice().count(), 0, "a Redo is not a removal just made");
    });

    test("a change of the order or of the cuts ends the notice for good, also when it is taken back", async () => {
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      await notice().waitFor();
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      await page.getByTestId("workspace-arrange").click();
      await notice().waitFor(); // looking elsewhere changes nothing
      await cell(0).click();
      await page.keyboard.press("Alt+End");
      await shown(["c003", "c004", "c005", "c002"]);
      await notice().waitFor({ state: "detached" });
      await menuOff(["edit.redo"]);
      await page.keyboard.press("Control+z");
      await shown(["c002", "c003", "c004", "c005"]);
      await settled();
      assert.equal(await notice().count(), 0, "after the Undo of the move");

      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(3);
      await notice().waitFor();
      const added = await call(env.client.api.POST("/cuts/import", { body: { files: [images[5]!] } }));
      await count(4);
      await notice().waitFor({ state: "detached" });
      await call(env.client.api.POST("/cuts/import/undo", { body: { ids: added.cuts.map((cut) => cut.id), restoreBlank: false } }));
      await menuOff(["edit.redo"]);
      await settled();
      assert.equal(await notice().count(), 0, "after the import was taken back");
    });

    test("an Edit command of the menu for another opening is not run, and says so", async () => {
      const opening = (await call(env.client.api.GET("/project"))).opening;
      await cell(0).click();
      await page.keyboard.press("Delete");
      await count(4);
      await answered(["edit.redo"]);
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
      await answered(["edit.redo"]);
      await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", {
        params: { path: { after: "c001", before: "c002" } }, body: { text: "typed meanwhile" },
      }));
      const added = await call(env.client.api.POST("/cuts/import", { body: { files: [images[5]!] } }));
      await count(5);
      await menuOff(["edit.undo", "edit.redo"]);
      await notice().waitFor({ state: "detached" });
      const before = await project();
      const sent = sentSteps();
      await page.keyboard.press("Control+z");
      await problem("cuts were added or removed since");
      assert.deepEqual(sent, [], "a step that is shown as blocked is not sent");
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
