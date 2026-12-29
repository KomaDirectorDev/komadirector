// Arrange workspace in a browser: open a 300-cut project, virtual grid, reorder by dragging
// (single and multi-select) and by keyboard, import through the shell's dialog, remove, thumbnail size setting,
// storyboard import (FR-5).
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { cp } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page, Request } from "playwright-core";
import { dragCut } from "@komadirector/shell-contract/testing/drag";
import { BROWSERS, type Env, browserNames, cutOrder, openUi, saveOnFailure, projectWithCuts, startEnv, writeImages } from "./harness.ts";

const SAMPLE = path.resolve(import.meta.dirname, "../../../../core/tests/fixtures/storyboard");

const cell = (page: Page, index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);


async function waitOrder(env: Env, check: (order: string[]) => boolean, what: string): Promise<string[]> {
  const deadline = Date.now() + 10_000;
  for (;;) {
    const order = await cutOrder(env);
    if (check(order)) return order;
    if (Date.now() > deadline) throw new Error(`order never matched: ${what}; got ${order.slice(0, 8).join(",")}…`);
    await new Promise((r) => setTimeout(r, 100));
  }
}

for (const name of browserNames) {
  // Six cuts in a small window: the 4th cut is in the second row, at the lower edge of the grid.
  describe(`arrange in a small window (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `arrange small window (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 6);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.setViewportSize({ width: 1024, height: 768 });
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: "6 cuts" }).waitFor();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("a drag held at the lower edge scrolls the grid, and dragCut still drops at its target", async () => {
      const grid = page.getByTestId("cut-grid");
      const scrolled = () => grid.evaluate((el) => ({ top: el.scrollTop, max: el.scrollHeight - el.clientHeight }));
      // Put the lower edge of the grid just below the middle of the 4th cut, where the pointer will rest.
      const target = (await cell(page, 3).boundingBox())!;
      const box = (await grid.boundingBox())!;
      const middle = target.y + target.height / 2;
      await page.setViewportSize({ width: 1024, height: Math.round(768 + middle + 4 - (box.y + box.height)) });
      await cell(page, 0).locator("img").evaluate((img: HTMLImageElement) => img.decode());

      // The pointer rests over the 4th cut while the grid scrolls to its end under it. The drop line moves on
      // to the right of the last cut, and the cut lands there: the order of the failures.
      const before = await cutOrder(env);
      const from = (await cell(page, 0).boundingBox())!;
      const to = (await cell(page, 3).boundingBox())!;
      await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
      await page.mouse.down();
      await page.mouse.move(to.x + to.width * 0.2, to.y + to.height / 2, { steps: 12 });
      const deadline = Date.now() + 10_000;
      for (let at = await scrolled(); at.max <= 0 || at.top < at.max - 1; at = await scrolled()) {
        assert.ok(Date.now() < deadline, `the grid did not scroll to its end: ${JSON.stringify(at)}`);
        await page.waitForTimeout(50);
      }
      // The line follows with the next render: release only once it stands to the right of the last cut.
      for (;;) {
        const line = (await page.getByTestId("drop-line").boundingBox())!;
        const last = (await cell(page, 5).boundingBox())!;
        const right = last.x + last.width;
        if (line.x >= right - 2 && line.x <= right + 12 && Math.abs(line.y - last.y) <= 2) break;
        assert.ok(Date.now() < deadline, `the drop line is not right of the last cut: line ${JSON.stringify(line)}, last cut ${JSON.stringify(last)}`);
        await page.waitForTimeout(50);
      }
      await page.mouse.up();
      const held = await waitOrder(env, (o) => o[0] !== before[0], "the held cut moved");
      assert.deepEqual(held, [...before.slice(1), before[0]]);
      await page.getByTestId("drop-line").waitFor({ state: "detached" });
      await page.waitForTimeout(100); // dnd-kit ignores clicks for 50 ms after a drag

      // The same drag with the helper follows the target.
      await grid.evaluate((el) => el.scrollTo(0, 0));
      await cell(page, 0).and(page.locator(`[data-cut-id="${held[0]}"]`)).waitFor();
      await dragCut(page, cell(page, 0), cell(page, 3), "left");
      const order = await waitOrder(env, (o) => o[0] !== held[0], "the first cut moved");
      assert.deepEqual(order, [held[1], held[2], held[0], held[3], held[4], held[5]]);
    });
  });

  describe(`arrange (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `arrange (${name})`));
    const imageWidths = new Set<string>();

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 300);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      page.on("request", (r) => {
        const url = new URL(r.url());
        if (url.pathname.startsWith("/img/")) imageWidths.add(url.searchParams.get("w") ?? "");
      });
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("opens a 300-cut project; the grid renders only what is visible", async () => {
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: "300 cuts" }).waitFor();
      await cell(page, 0).locator("img").evaluate((img: HTMLImageElement) => img.decode());
      const rendered = await page.locator("[data-testid=cut-cell]").count();
      assert.ok(rendered > 0 && rendered < 120, `rendered ${rendered} cells`);
      // Scroll to the end: the last cut is reachable, and the first rows left the DOM.
      await page.getByTestId("cut-grid").evaluate((el) => el.scrollTo(0, el.scrollHeight));
      await cell(page, 299).waitFor();
      assert.equal(await cell(page, 0).count(), 0);
      await page.getByTestId("cut-grid").evaluate((el) => el.scrollTo(0, 0));
      await cell(page, 0).waitFor();
    });

    test("images are requested at thumbnail tiers only", async () => {
      assert.ok(imageWidths.size > 0);
      for (const w of imageWidths) assert.ok(["128", "256", "512"].includes(w), `requested w=${w}`);
    });

    test("drag one cut to a new place", async () => {
      const before = await cutOrder(env);
      await dragCut(page, cell(page, 0), cell(page, 3), "left"); // drop before the 4th cut
      const order = await waitOrder(env, (o) => o[2] === before[0], "first cut moved to index 2");
      assert.deepEqual(order.slice(0, 4), [before[1], before[2], before[0], before[3]]);
      assert.equal(order.length, 300);
    });

    /**
     * Drags cut 0 until the drop line stands before the 4th cut; then, in one task, scrolls by a row and
     * releases over the cut at `releaseAt`. Nothing renders in between, so the line is certainly still where
     * it was: no timing is involved. Returns the order before and after.
     */
    async function releaseAfterScroll(releaseAt: number): Promise<{ before: string[]; order: string[] }> {
      const before = await cutOrder(env);
      const from = (await cell(page, 0).boundingBox())!;
      const to = (await cell(page, 3).boundingBox())!;
      await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
      await page.mouse.down();
      await page.mouse.move(to.x + to.width * 0.2, to.y + to.height / 2, { steps: 12 });
      const deadline = Date.now() + 10_000;
      for (;;) {
        const line = await page.getByTestId("drop-line").boundingBox();
        if (line && Math.abs(line.x + line.width / 2 - to.x) < to.width * 0.25) break;
        assert.ok(Date.now() < deadline, `the drop line did not reach the 4th cut: ${JSON.stringify(line)}`);
        await page.waitForTimeout(50);
      }
      const over = (await cell(page, releaseAt).boundingBox())!;
      const at = { x: over.x + over.width * 0.2, y: over.y + over.height / 2 };
      const seen = await page.getByTestId("cut-grid").evaluate((grid, { x, y }) => {
        const line = () => (document.querySelector("[data-testid=drop-line]") as HTMLElement).style.cssText;
        const row = grid.querySelector("[data-testid=cut-cell]")!.getBoundingClientRect().height;
        const drawn = line();
        grid.scrollTop += row;
        const unchanged = line() === drawn;
        document.dispatchEvent(new PointerEvent("pointerup", { clientX: x, clientY: y, bubbles: true, isPrimary: true, pointerType: "mouse" }));
        return { scrolled: grid.scrollTop, row, unchanged };
      }, at);
      await page.mouse.up(); // the drag is over; this only lets go of the button
      assert.ok(seen.scrolled >= seen.row - 1 && seen.unchanged, `scrolled a row under the unchanged line: ${JSON.stringify(seen)}`);
      const order = await waitOrder(env, (o) => o[0] !== before[0], "the first cut moved");
      await page.getByTestId("drop-line").waitFor({ state: "detached" });
      await page.waitForTimeout(100); // dnd-kit ignores clicks for 50 ms after a drag
      await page.getByTestId("cut-grid").evaluate((el) => el.scrollTo(0, 0));
      await cell(page, 0).and(page.locator(`[data-cut-id="${order[0]}"]`)).waitFor();
      return { before, order };
    }

    test("a cut lands at the drop line when the grid has scrolled under a resting pointer", async () => {
      const { before, order } = await releaseAfterScroll(3);
      assert.deepEqual(order.slice(0, 4), [before[1], before[2], before[0], before[3]]);
    });

    test("a cut lands at the pointer when the drop line has not followed its last move yet", async () => {
      const { before, order } = await releaseAfterScroll(2);
      assert.deepEqual(order.slice(0, 4), [before[1], before[0], before[2], before[3]]);
    });

    test("select several with Shift-click and drag them together", async () => {
      const before = await cutOrder(env);
      await cell(page, 5).click();
      await cell(page, 7).click({ modifiers: ["Shift"] });
      assert.equal(await page.locator("[data-testid=cut-cell][aria-selected=true]").count(), 3);
      await page.getByTestId("selected-panel").filter({ hasText: "3 cuts selected" }).waitFor();
      await dragCut(page, cell(page, 6), cell(page, 1), "left");
      const order = await waitOrder(env, (o) => o[1] === before[5], "three cuts moved to index 1");
      assert.deepEqual(order.slice(0, 5), [before[0], before[5], before[6], before[7], before[1]]);
    });

    test("a selection that includes cuts scrolled out of view moves together", async () => {
      const before = await cutOrder(env);
      const grid = page.getByTestId("cut-grid");
      await grid.evaluate((el) => el.scrollTo(0, el.scrollHeight));
      await cell(page, 299).click();
      await grid.evaluate((el) => el.scrollTo(0, 0));
      await cell(page, 0).click({ modifiers: [process.platform === "darwin" ? "Meta" : "Control"] });
      assert.equal(await cell(page, 299).count(), 0, "the last cut is not rendered");
      await dragCut(page, cell(page, 0), cell(page, 4), "left");
      const order = await waitOrder(env, (o) => o[4] === before[299], "first and last cut moved before the 5th");
      assert.deepEqual(order.slice(0, 6), [before[1], before[2], before[3], before[0], before[299], before[4]]);
      assert.equal(order.length, 300);
    });

    test("Alt+arrow keys reorder with the same core request as a drag", async () => {
      const moves: unknown[] = [];
      const record = (r: Request) => {
        if (r.method() === "POST" && new URL(r.url()).pathname === "/cuts/move") moves.push(r.postDataJSON());
      };
      page.on("request", record);
      try {
        await page.getByTestId("arrange-hint").filter({ hasText: /arrow keys to reorder/ }).waitFor();
        const before = await cutOrder(env);
        // By pointer: the first cut dropped before the third.
        await dragCut(page, cell(page, 0), cell(page, 2), "left");
        const dragged = await waitOrder(env, (o) => o[1] === before[0], "first cut dragged to index 1");
        // Back by keyboard (the dragged cut stays selected), then the same move by keyboard.
        await page.keyboard.press("Alt+ArrowLeft");
        await waitOrder(env, (o) => o[0] === before[0], "moved back to the start");
        await page.keyboard.press("Alt+ArrowRight");
        assert.deepEqual(await waitOrder(env, (o) => o[1] === before[0], "moved right by keyboard"), dragged);
        assert.equal(moves.length, 3);
        assert.deepEqual(moves[2], moves[0], "keyboard and drag send the same /cuts/move request");
        const status = page.getByTestId("cut-grid-status");
        assert.match((await status.textContent()) ?? "", /^Moved .+ to position 2 of \d+\.$/);
        assert.equal(await status.getAttribute("role"), "status");
      } finally {
        page.off("request", record);
      }
    });

    test("keyboard selection and moves of several cuts, announced", async () => {
      const grid = page.getByTestId("cut-grid");
      const status = page.getByTestId("cut-grid-status");
      const selected = page.getByRole("option", { selected: true });
      const waitForActiveSelection = async (index: number) => {
        const option = cell(page, index).and(selected);
        await option.waitFor();
        const id = await option.getAttribute("id");
        // The listbox keeps focus and points at the active cut.
        await grid.and(page.locator(`:focus[aria-activedescendant="${id}"]`)).waitFor();
      };
      await cell(page, 4).click();
      await waitForActiveSelection(4);
      await page.keyboard.press("Shift+ArrowRight");
      await waitForActiveSelection(5);
      await page.keyboard.press("Shift+ArrowRight");
      await waitForActiveSelection(6);
      assert.equal(await grid.getByRole("option", { selected: true }).count(), 3);
      const before = await cutOrder(env);
      const firstMovingCut = page.locator(`[data-cut-id="${before[4]}"]`).and(selected);
      await page.keyboard.press("Alt+ArrowLeft");
      let order = await waitOrder(env, (o) => o[3] === before[4], "three cuts one place left");
      assert.deepEqual(order.slice(2, 8), [before[2], before[4], before[5], before[6], before[3], before[7]]);
      // The core order and the announcement can update before the grid renders the new positions.
      await cell(page, 3).and(firstMovingCut).waitFor();
      await page.keyboard.press("Alt+Home");
      order = await waitOrder(env, (o) => o[0] === before[4], "three cuts to the start");
      assert.deepEqual(order.slice(0, 4), [before[4], before[5], before[6], before[0]]);
      await status.filter({ hasText: `Moved 3 cuts to positions 1–3 of ${order.length}.` }).waitFor();
      await cell(page, 0).and(firstMovingCut).waitFor();
      // Nothing further to go: no request, and the reader hears why.
      await page.keyboard.press("Alt+ArrowLeft");
      await status.filter({ hasText: "cannot move further" }).waitFor();
      // End reaches a cut that is not rendered yet: the grid scrolls to it.
      await page.keyboard.press("End");
      await waitForActiveSelection(order.length - 1);
      await page.keyboard.press("Home");
      await waitForActiveSelection(0);
    });

    test("import through the shell's file dialog adds cuts at the end", async () => {
      const files = await writeImages(path.join(env.work, `extra-${name}`), 2, "extra");
      await page.evaluate((paths) => {
        (globalThis as unknown as { __komaDirectorMockDriver: { stubOpenDialog(p: string[]): void } }).__komaDirectorMockDriver.stubOpenDialog(paths);
      }, files);
      await page.getByTestId("import-files").click();
      await page.getByTestId("cut-count").filter({ hasText: "302 cuts" }).waitFor();
      assert.equal((await cutOrder(env)).length, 302);
    });

    test("files dropped on the window are imported", async () => {
      const files = await writeImages(path.join(env.work, `dropped-${name}`), 1, "dropped");
      await page.evaluate((paths) => {
        (globalThis as unknown as { __komaDirectorMockDriver: { dropFiles(p: string[]): void } }).__komaDirectorMockDriver.dropFiles(paths);
      }, files);
      await page.getByTestId("cut-count").filter({ hasText: "303 cuts" }).waitFor();
    });

    test("remove selected cuts with the Delete key after confirming", async () => {
      const before = await cutOrder(env);
      page.once("dialog", (d) => void d.accept());
      await cell(page, 0).click();
      await page.keyboard.press("Delete");
      await page.getByTestId("cut-count").filter({ hasText: "302 cuts" }).waitFor();
      assert.deepEqual(await cutOrder(env), before.slice(1));
    });

    test("the thumbnail size is stored in the core's app settings", async () => {
      await page.getByTestId("thumb-size").selectOption("large");
      const deadline = Date.now() + 5000;
      for (;;) {
        const settings = await call(env.client.api.GET("/settings"));
        if (settings.values["ui.arrange.thumbSize"] === "large") break;
        assert.ok(Date.now() < deadline, "setting not stored");
        await new Promise((r) => setTimeout(r, 100));
      }
      assert.equal(await page.evaluate(() => localStorage.length), 0, "nothing in web storage");
    });

    test("a storyboard JSON file imports with its in-between plan", async () => {
      // A sample written by a storyboard tool (core/tests/fixtures/storyboard/README.md), in the tool's layout.
      const sample = path.join(env.work, `storyboard-${name}`);
      await cp(SAMPLE, sample, { recursive: true });
      const before = await cutOrder(env);
      await page.evaluate((paths) => {
        (globalThis as unknown as { __komaDirectorMockDriver: { stubOpenDialog(p: string[]): void } }).__komaDirectorMockDriver.stubOpenDialog(paths);
      }, [path.join(sample, "work", "sample", "storyboard.json")]);
      await page.getByTestId("import-storyboard").click();
      await page.getByTestId("cut-count").filter({ hasText: `${before.length + 12} cuts` }).waitFor();
      await page.getByTestId("storyboard-summary").filter({ hasText: "12 cuts, 11 gap prompts" }).waitFor();
      const view = await call(env.client.api.GET("/project"));
      const added = view.project.cuts.slice(before.length).map((c) => c.id);
      const prompted = view.project.gaps.filter((g) => added.includes(g.after) && added.includes(g.before) && g.prompt.text !== "");
      assert.equal(prompted.length, 11);
    });
  });
}
