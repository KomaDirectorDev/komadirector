/**
 * A place that has no plugin to offer says that plugins are loading until the list of plugins is there. Only the
 * list itself can say that none is installed.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { afterEach, test } from "node:test";
import type { Page } from "playwright-core";
import { BROWSERS, browserNames, leavePage, openAssistantDock, openUi, projectWithCuts, saveOnFailure, startEnv, unrouteAndWait } from "./harness.ts";

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "plugins-loading"));

/** The assistant's agents that come from a plugin. */
const AGENTS = ["Antigravity (agy)", "Claude Code", "Codex"];
const LOADING = "Loading plugins…";
const NONE = /\bno\b[^.]*\bplugins?\b|not installed|none ready/i;

/** The texts in the surface `area` about plugins that are missing or on their way; an option of a select counts. */
async function pluginTexts(page: Page, area: string): Promise<string[]> {
  const surface = page.getByTestId(area);
  await surface.waitFor();
  const texts = await surface.locator("p, span, option").evaluateAll((els) => els
    .filter((el) => el.childElementCount === 0 && (el instanceof HTMLOptionElement ? el.parentElement! : el).getClientRects().length > 0)
    .map((el) => el.textContent!.trim()));
  return texts.filter((text) => NONE.test(text) || /loading plugins|could not be read/i.test(text));
}

for (const name of browserNames) {
  test(`no place calls a plugin missing before the list is there (${name})`, { timeout: 90_000 }, async () => {
    const env = await startEnv();
    try {
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "plugins.default.render" } }, body: "render.gone" as never }));
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;

        /** Each place: how to get there, its surface, and what it says when the list is there and has no plugin for it. */
        const places: { place: string; area: string; go: () => Promise<void>; none: string[]; waits?: string[] }[] = [
          {
            place: "Export",
            area: "timeline-export",
            go: async () => {
              await page.getByTestId("workspace-timeline").click();
              await page.getByTestId("timeline-export").waitFor();
            },
            none: ["No render plugin is installed."],
          },
          {
            place: "Fill",
            area: "fill-workspace",
            go: async () => {
              await page.getByTestId("workspace-fill").click();
              await page.getByTestId("fill-advanced-toggle").click();
              await page.getByTestId("fill-advanced-settings").waitFor();
            },
            none: ["No prompt plugins", "No classifier plugin", "No generation plugins", "No generation plugin is installed."],
          },
          {
            place: "Preprocessing",
            area: "preprocess-panel",
            go: async () => {
              await page.getByTestId("workspace-arrange").click();
              const back = page.getByTestId("back-to-grid");
              if (await back.isVisible()) await back.click();
              await page.getByTestId("cut-cell").first().click();
              await page.getByTestId("preprocess-panel").waitFor();
            },
            none: ["No preprocess plugins"],
          },
          {
            place: "Page view",
            area: "split-side-panel",
            go: async () => {
              await page.evaluate((file) => {
                const driver = (globalThis as unknown as { __komaDirectorMockDriver: { stubOpenDialog(paths: string[]): void } }).__komaDirectorMockDriver;
                driver.stubOpenDialog([file]);
              }, path.join(env.work, "images", "img001.png"));
              await page.getByTestId("split-pages").click();
              await page.getByTestId("split-side-panel").waitFor();
            },
            none: ["No segment plugin available."],
          },
          {
            place: "Assistant",
            area: "assistant-agent-select",
            go: async () => {
              if (!(await page.getByTestId("assistant-dock").isVisible())) await openAssistantDock(page);
            },
            waits: [LOADING, ...AGENTS.map((agent) => `${agent} — ${LOADING}`)],
            none: AGENTS.map((agent) => `${agent} — Plugin not installed`),
          },
          {
            place: "Settings, Agents",
            area: "settings-agents",
            go: async () => {
              await page.getByTestId("settings-button").click();
              await page.getByTestId("settings-nav-agents").click();
              await page.getByTestId("settings-agents").waitFor();
            },
            none: ["Not installed", "Plugin not installed"],
          },
          {
            place: "Settings, Default plugins",
            area: "settings-default-plugins",
            go: async () => {
              await page.getByTestId("settings-nav-plugins").click();
              await page.getByTestId("settings-default-plugins").waitFor();
            },
            none: ["No plugin", "render.gone (not installed)"],
          },
          {
            place: "Settings, Connections",
            area: "settings-connections",
            go: async () => {
              await page.getByTestId("settings-nav-connections").click();
              const check = page.getByTestId("service-gemini-check");
              if (await check.isEnabled()) {
                await check.click();
                await page.getByTestId("service-gemini-result").waitFor();
              }
            },
            none: ["No plugin of this service is installed."],
          },
        ];

        /** Loads the page again with `answer` for the list of plugins. */
        const load = async (answer: Parameters<Page["route"]>[1], whileAway?: () => Promise<void>) => {
          const loadAgain = await leavePage(page);
          await whileAway?.();
          await page.route("**/plugins", answer);
          await loadAgain();
          await page.getByTestId("project-name").filter({ hasText: "project-" }).waitFor();
        };

        // The list is on its way. The project is made only now: a page that has the real list classifies the gap Fill
        // shows, the project keeps the class, and Fill then rightly misses no classifier.
        let release!: () => void;
        const held = new Promise<void>((resolve) => (release = resolve));
        const empty = JSON.stringify({ contractVersion: "1", knownCapabilities: [], plugins: [], problems: [] });
        const fulfilEmpty = { status: 200, contentType: "application/json", body: empty };
        try {
          await load(async (route) => {
            await held;
            await route.fulfill(fulfilEmpty);
          }, () => projectWithCuts(env, 2));
          for (const { place, area, go, waits = [LOADING] } of places) {
            await go();
            const texts = await pluginTexts(page, area);
            assert.deepEqual(texts.filter((text) => NONE.test(text)), [], `${place} before the list`);
            for (const text of waits) assert.ok(texts.includes(text), `${place} says "${text}": ${texts.join(" | ")}`);
          }
          // It arrives, and has no plugin. The last place shows it without being opened again.
          release();
          await page.getByTestId("service-gemini-check").and(page.locator(":enabled")).waitFor();
          await page.getByTestId("settings-dialog").getByRole("button", { name: "Done" }).click();
          for (const { place, area, go, none } of places) {
            await go();
            const texts = await pluginTexts(page, area);
            for (const text of none) assert.ok(texts.includes(text), `${place} says "${text}": ${texts.join(" | ")}`);
            assert.deepEqual(texts.filter((text) => text.includes(LOADING)), [], `${place} waits no more`);
          }
        } finally {
          await unrouteAndWait(page, release);
        }

        // The list cannot be read: nobody knows what is installed.
        try {
          await load((route) => route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ type: "InternalError", message: "broken" }) }));
          await places[0]!.go();
          await page.getByTestId("timeline-export").getByText("The list of plugins could not be read.").waitFor();
          assert.deepEqual((await pluginTexts(page, "timeline-export")).filter((text) => NONE.test(text)), []);
        } finally {
          await unrouteAndWait(page);
        }
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
