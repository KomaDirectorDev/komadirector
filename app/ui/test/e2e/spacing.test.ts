import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";
import { BROWSERS, browserNames, openUi, projectWithCuts, startEnv } from "./harness.ts";

for (const name of browserNames) {
  test(`controls fit with the Assistant dock open and closed (${name})`, async () => {
    const env = await startEnv({ coreEnv: { GEMINI_API_KEY: "" } });
    const browser = await BROWSERS[name]!.launch({ headless: true }).catch(async (error: unknown) => {
      await env.close();
      throw error;
    });
    try {
      await projectWithCuts(env, 4);
      const page = await openUi(browser, env);
      const violations: string[] = [];
      const screenshots = process.env.KOMADIRECTOR_SPACING_SCREENSHOTS;
      if (screenshots) await mkdir(screenshots, { recursive: true });
      for (const theme of ["light", "dark"] as const) {
        await page.emulateMedia({ colorScheme: theme });
        for (const width of [1280, 1920]) {
          await page.setViewportSize({ width, height: 900 });
          for (const dock of ["closed", "open"]) {
            const indicator = page.getByTestId("assistant-indicator");
            if ((await indicator.getAttribute("aria-pressed") === "true") !== (dock === "open")) await indicator.click();
            await page.getByTestId("assistant-dock").waitFor({ state: dock === "open" ? "visible" : "hidden" });
            for (const screen of ["arrange", "fill", "timeline", "settings"] as const) {
              const prefix = screen === "settings" ? "settings-button" : `workspace-${screen}`;
              await page.getByTestId(prefix).click();
              if (screen === "settings") await page.getByTestId("settings-connections").waitFor();
              if (screen === "timeline") await page.getByTestId("export-fps").waitFor();
              const issues = await page.evaluate((screen) => {
                const issues: string[] = [];
                if (document.documentElement.scrollWidth > innerWidth) issues.push("page scrolls horizontally");
                // Workspace switcher: equal widths and heights, equal steps between buttons
                // (neighbours share one border), labels centred and not clipped.
                const switcher = ["arrange", "fill", "timeline"].map((id) => document.querySelector<HTMLElement>(`[data-testid="workspace-${id}"]`)!);
                const rects = switcher.map((button) => button.getBoundingClientRect());
                const describe = rects.map((r, i) => `${switcher[i]!.textContent} ${r.width.toFixed(1)}x${r.height.toFixed(1)} @${r.left.toFixed(1)}`).join(", ");
                if (Math.max(...rects.map((r) => r.width)) - Math.min(...rects.map((r) => r.width)) > 1) issues.push(`workspace buttons differ in width: ${describe}`);
                if (Math.max(...rects.map((r) => r.height)) - Math.min(...rects.map((r) => r.height)) > 1) issues.push(`workspace buttons differ in height: ${describe}`);
                const overlaps = rects.slice(1).map((r, i) => rects[i]!.right - r.left);
                if (overlaps.some((o) => Math.abs(o - overlaps[0]!) > 1)) issues.push(`workspace buttons are not evenly spaced: ${describe}`);
                if (overlaps.some((o) => o > 1.5)) issues.push(`workspace buttons overlap by more than a shared border: ${describe}`);
                for (const [i, button] of switcher.entries()) {
                  if (button.scrollWidth > button.clientWidth) issues.push(`workspace label clipped: ${button.textContent}`);
                  const range = document.createRange();
                  range.selectNodeContents(button);
                  const label = range.getBoundingClientRect();
                  const r = rects[i]!;
                  if (Math.abs(label.left - r.left - (r.right - label.right)) > 1.5) issues.push(`workspace label not centred: ${button.textContent}`);
                }
                const areas = document.querySelectorAll<HTMLElement>(".arrange-main .toolbar, .fill-workbench, .fill-inspector, .timeline-workspace, .settings-pane");
                for (const area of areas) {
                  if (area.clientWidth && area.scrollWidth > area.clientWidth + 1) issues.push(`horizontal overflow: ${area.className}`);
                }
                const selector = {
                  arrange: '[data-testid="arrange-hint"], [data-testid="split-pages"], [data-testid="thumb-size"]',
                  fill: '[data-testid="compare-mode"] button',
                  timeline: '[data-testid="export-fps"], [data-testid="export-size"]',
                  settings: '[data-testid="settings-connections"] :is(.settings-card input, .settings-card button)',
                }[screen];
                const height = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--control-h"));
                for (const control of document.querySelectorAll<HTMLElement>(selector)) {
                  if (control.dataset.testid === "arrange-hint") {
                    const lineHeight = parseFloat(getComputedStyle(control).lineHeight);
                    if (control.offsetHeight > 3 * lineHeight) issues.push("Arrange hint breaks into more than three lines");
                  } else if (control.offsetHeight !== height) {
                    issues.push(`${control.dataset.testid ?? control.textContent} is ${control.offsetHeight}px high, expected ${height}px`);
                  }
                }
                // Timeline clips, candidate cards and thread history are buttons with stacked content.
                for (const button of document.querySelectorAll("button:not(.timeline-clip > button, .cand-chip, .assistant-history-list button)")) {
                  if (!button.getClientRects().length || !button.textContent?.trim()) continue;
                  const range = document.createRange();
                  range.selectNodeContents(button);
                  if (range.getBoundingClientRect().height > 1.6 * parseFloat(getComputedStyle(button).fontSize)) {
                    issues.push(`multiline: ${button.textContent.trim()}`);
                  }
                }
                return issues;
              }, screen);
              const key = `${name}-${theme}-${width}-${dock}-${screen}`;
              violations.push(...issues.map((issue) => `${key}: ${issue}`));
              if (screenshots) await page.screenshot({ path: path.join(screenshots, `${key}.png`) });
              if (screen === "settings") await page.keyboard.press("Escape");
            }
          }
        }
      }
      assert.equal(violations.join("\n"), "");
    } finally {
      await browser.close();
      await env.close();
    }
  });
}
