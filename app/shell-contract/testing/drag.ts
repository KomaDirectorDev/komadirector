// Test helper shared by the UI tests in a browser (ui/test/e2e) and the Electron app tests
// (shell-electron/test): both drive the same Arrange grid through Playwright. Types only from
// playwright-core, so the contract package gains no runtime dependency.
import type { Locator, Page } from "playwright-core";

/** How long the target and the drop line must stand still before the release; the grid scrolls every 5 ms. */
const REST_MS = 100;

/** Where `locator` is, or null when it is not rendered within a second (Playwright would wait 30 s). */
const boxOf = (locator: Locator) => locator.boundingBox({ timeout: 1_000 }).catch(() => null);

/**
 * Drags from the centre of `from` to the left (or right) edge area of `to` and releases only once the
 * drop line stands at that edge. The target is measured again on every try: on a loaded machine the
 * grid can still be settling when the drag starts, and a release aimed at stale coordinates dropped
 * the cut somewhere else (observed in CI).
 *
 * The line alone is not enough: a target near the lower or upper edge of the grid makes the grid
 * scroll under the resting pointer, as it should, so the line stands at the target for a moment and then
 * moves on. The target must also have stood still for `REST_MS`; when it moved, the pointer goes after it.
 */
export async function dragCut(page: Page, from: Locator, to: Locator, side: "left" | "right"): Promise<void> {
  const a = await from.boundingBox();
  if (!a) throw new Error("drag source has no bounding box");
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2);
  await page.mouse.down();
  await page.mouse.move(a.x + a.width / 2 + 10, a.y + a.height / 2, { steps: 3 });
  const line = page.locator("[data-testid=drop-line]");
  const deadline = Date.now() + 15_000;
  let last = "no drop line";
  for (;;) {
    const b = await boxOf(to);
    if (b) {
      await page.mouse.move(side === "left" ? b.x + b.width * 0.2 : b.x + b.width * 0.8, b.y + b.height / 2, { steps: 12 });
      const edge = side === "left" ? b.x : b.x + b.width;
      const settle = Date.now() + 2_000;
      let atTarget: number | null = null; // since when the line has stood at the unmoved target
      while (Date.now() < settle) {
        const box = await boxOf(line);
        const now = await boxOf(to);
        if (!now || Math.abs(now.x - b.x) > 0.5 || Math.abs(now.y - b.y) > 0.5) {
          // The grid scrolled or was laid out again: this aim is stale.
          last = now ? `the target moved from y=${Math.round(b.y)} to y=${Math.round(now.y)}` : "the target is not rendered";
          console.info(`dragCut: ${last}; aiming again`);
          break;
        }
        if (box && Math.abs(box.x + box.width / 2 - edge) <= b.width * 0.25 && box.y <= b.y + b.height / 2 && box.y + box.height >= b.y + b.height / 2) {
          atTarget ??= Date.now();
          if (Date.now() - atTarget < REST_MS) {
            await page.waitForTimeout(20);
            continue;
          }
          await page.mouse.up();
          await line.waitFor({ state: "detached" });
          // dnd-kit swallows clicks for 50 ms after a drag ends (so the release is not a click); a person
          // never clicks that fast, a test does.
          await page.waitForTimeout(100);
          return;
        }
        atTarget = null;
        last = box ? `drop line at x=${Math.round(box.x)}, target edge at x=${Math.round(edge)}` : "no drop line";
        await page.waitForTimeout(50);
      }
    } else {
      await page.waitForTimeout(50);
    }
    if (Date.now() > deadline) {
      await page.mouse.up();
      throw new Error(`the drop line never reached the target: ${last}`);
    }
  }
}
