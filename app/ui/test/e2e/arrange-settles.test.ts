// The Arrange grid comes to rest at every window height. Its cells take their size from the grid's
// inner width, so a scrollbar that comes and goes with their height made each other's reason: the cells
// jumped between two sizes on every frame, for as long as the window kept that height.
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

/** Inner width of the desktop app's window at its default size on Windows, where was seen. */
const WIDTH = 1384;

interface Layout {
  settled: boolean;
  layouts: string[];
  /** How far the cuts reach below the grid's outer height (negative: room is left). */
  overflow: number;
  scrollbar: number;
}

/**
 * Whether the grid's layout stops changing at each of these app heights: unchanged for 4 frames
 * in a row, within 60 frames. A grid that jumps does so on nearly every frame: before the fix no height that
 * never settled stood still for more than one (both browsers). The height is set on `html`, from which the whole app takes its own, as it does from
 * the window: resizing the window for each height took WebKit longer than the frames. The window must be at
 * least as high as the highest, or the document would scroll.
 */
function layoutsSettle(page: Page, heights: number[]): Promise<Layout[]> {
  return page.evaluate(async (heights) => {
    const grid = document.querySelector<HTMLElement>("[data-testid=cut-grid]")!;
    const content = grid.querySelector<HTMLElement>(".cut-grid-content")!;
    const results: Layout[] = [];
    for (const height of heights) {
      document.documentElement.style.height = `${height}px`;
      const seen: string[] = [];
      let same = 0;
      for (let frame = 0; frame < 60 && same < 4; frame++) {
        await new Promise((resolve) => requestAnimationFrame(resolve));
        const cell = grid.querySelector("[data-testid=cut-cell]")!.getBoundingClientRect();
        const now = `grid ${grid.clientWidth}x${grid.clientHeight}, cell ${cell.width}x${cell.height}, content ${content.offsetHeight}`;
        same = now === seen.at(-1) ? same + 1 : 0;
        seen.push(now);
      }
      results.push({
        settled: same >= 4,
        layouts: [...new Set(seen.slice(-10))],
        overflow: content.offsetHeight - grid.offsetHeight,
        scrollbar: grid.offsetWidth - grid.clientWidth,
      });
    }
    return results;
  }, heights);
}

for (const name of browserNames) {
  // Nearly all the time goes into waiting for frames, so the cases run side by side. Each has a core of its
  // own: the thumbnail size is a setting, and a core tells every page about a changed setting.
  describe(`the Arrange grid settles (${name})`, { concurrency: true }, () => {
    const pages = new Map<string, Page>();
    let browser: Browser;
    afterEach((t) => saveOnFailure(() => pages.get(t.name), `arrange settles (${name})`)(t as { name: string }));

    before(async () => {
      // Playwright hides the scrollbars of a headless Chromium; the desktop app shows them.
      browser = await BROWSERS[name]!.launch({ headless: true, ...(name === "chromium" && { ignoreDefaultArgs: ["--hide-scrollbars"] }) });
    });
    after(() => browser?.close());

    async function openArrange(env: Env, count: number): Promise<Page> {
      await projectWithCuts(env, count);
      const page = await openUi(browser, env);
      // Playwright's WebKit, and macOS by default, draw scrollbars that take no width. Give the grid one that
      // does, as macOS has when it is set to always show scrollbars.
      if (name === "webkit" || process.platform === "darwin") await page.addStyleTag({ content: ".cut-grid::-webkit-scrollbar { width: 15px; height: 15px; }" });
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: `${count} cuts` }).waitFor();
      return page;
    }

    /** Every app height around the one where the cuts just fit, from well too low to a little too high. */
    async function heightsThatNeverSettle(page: Page, below: number, above: number): Promise<{ bad: string[]; heights: string }> {
      await page.setViewportSize({ width: WIDTH, height: 4000 });
      const [tall] = await layoutsSettle(page, [4000]);
      assert.ok(tall!.settled, `with room to spare: ${tall!.layouts.join(" | ")}`);
      const lowest = 4000 + tall!.overflow - below;
      const heights = Array.from({ length: below + above + 1 }, (_, i) => lowest + i);
      await page.setViewportSize({ width: WIDTH, height: heights.at(-1)! });
      const results = await layoutsSettle(page, heights);
      // Without a scrollbar that takes width the test would prove nothing.
      assert.ok(results.some((result) => result.scrollbar > 0), "the grid has a scrollbar that takes width");
      const bad = results.flatMap((result, i) => (result.settled ? [] : [`${heights[i]}: ${result.layouts.join(" | ")}`]));
      return { bad, heights: `${lowest} to ${heights.at(-1)}` };
    }

    for (const [count, size] of [[6, "medium"], [6, "large"], [14, "small"], [14, "medium"], [14, "large"]] as const) {
      test(`${count} cuts, ${size} thumbnails`, async (t) => {
        const env = await startEnv();
        t.after(() => env.close());
        const page = await openArrange(env, count);
        pages.set(t.name, page);
        await page.getByTestId("thumb-size").selectOption(size);
        // A scrollbar of 15 px makes each row up to 23 px lower (one column): 5 rows of 4 stay below 40.
        const { bad, heights } = await heightsThatNeverSettle(page, 40, 5);
        t.diagnostic(`app heights ${heights}: ${bad.length} never settle`);
        assert.deepEqual(bad, []);
      });
    }
  });
}
