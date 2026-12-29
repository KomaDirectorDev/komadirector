// A setting written before the first `GET /settings` finishes stays on screen and in the settings.
// Both when the held pre-write read answers late with the old value (with no project open so `readForScope`
// does not re-read on its own) and when `GET /settings` fails.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, startEnv, unrouteAndWait } from "./harness.ts";

/** Waits until `read()` satisfies `ok`, or fails after `timeoutMs`. */
async function until<T>(read: () => Promise<T>, ok: (value: T) => boolean, what: string, timeoutMs = 10_000): Promise<T> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await read();
    if (ok(value)) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}; last: ${JSON.stringify(value)}`);
    await new Promise((resolve) => setTimeout(resolve, 60));
  }
}

for (const name of browserNames) {
  describe(`setting write before first read (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page | undefined;
    afterEach(saveOnFailure(() => page, `setting write before first read (${name})`));

    before(async () => {
      // No project open: `settingsScope` stays `null`, so `readForScope` does not re-read on its own.
      env = await startEnv();
      browser = await BROWSERS[name]!.launch();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("a held pre-write GET /settings answering late does not close the dock, and other keys are taken", async () => {
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "ui.assistant.open" } }, body: false as never }));
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "ui.theme" } }, body: "dark" as never }));

      page = await openUi(browser, env);
      let release = (): void => {};
      const released = new Promise<void>((resolve) => (release = resolve));
      let reloaded = false;
      let held = 0;
      page.on("framenavigated", (frame) => {
        if (frame === page!.mainFrame()) reloaded = true;
      });
      await page.route(/\/settings$/, async (route) => {
        if (reloaded && route.request().method() === "GET") {
          held += 1;
          if (held === 1) {
            // The core reads now, before the write: ui.assistant.open is false, ui.theme is "dark".
            const response = await route.fetch();
            await released;
            await route.fulfill({ response });
            return;
          }
        }
        await route.continue();
      });

      try {
        await page.reload();
        await page.getByTestId("no-project").waitFor({ timeout: 10_000 });
        await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 10_000 });
        await until(async () => held, (n) => n === 1, "first GET /settings to be held");

        // Open the assistant dock while the initial GET /settings is still on its way.
        await page.getByTestId("assistant-indicator").click();
        await page.getByTestId("assistant-dock").waitFor({ state: "visible", timeout: 10_000 });
        await until(
          async () => (await call(env.client.api.GET("/settings"))).values["ui.assistant.open"],
          (v) => v === true,
          "ui.assistant.open to be saved in the core",
        );

        // Now deliver the stale pre-write GET /settings response.
        release();
        await until(
          async () => page!.evaluate(() => document.documentElement.dataset.theme),
          (t) => t === "dark",
          "other keys (ui.theme) to be applied",
        );
        // Give the UI a moment to settle any state updates from the late response.
        await page.waitForTimeout(300);

        assert.equal(await page.getByTestId("assistant-dock").isVisible(), true, "the dock stayed open after the late pre-write read");
        assert.equal(
          await page.evaluate(() => document.documentElement.dataset.theme),
          "dark",
          "other keys (ui.theme) were taken",
        );
        assert.equal((await call(env.client.api.GET("/settings"))).values["ui.assistant.open"], true);
      } finally {
        await unrouteAndWait(page, release);
        await page.context().close();
        page = undefined;
      }
    });

    test("a default plugin saved before the first GET /settings answers stays chosen when that answer comes", async () => {
      await call(env.client.api.DELETE("/settings/values/{key}", { params: { path: { key: "plugins.default.prompt" } } }));

      page = await openUi(browser, env);
      let release = (): void => {};
      const released = new Promise<void>((resolve) => (release = resolve));
      let reloaded = false;
      let reads = 0;
      page.on("framenavigated", (frame) => {
        if (frame === page!.mainFrame()) reloaded = true;
      });
      await page.route(/\/settings$/, async (route) => {
        if (reloaded && route.request().method() === "GET") {
          reads += 1;
          if (reads === 1) {
            // The core reads now, before the write: no default plugin is stored.
            const response = await route.fetch();
            await released;
            await route.fulfill({ response });
          } else {
            // Later reads fail, so nothing but the write itself can put the choice on screen.
            await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ error: { type: "InternalError", message: "read failed" } }) });
          }
          return;
        }
        await route.continue();
      });

      try {
        await page.reload();
        await page.getByTestId("no-project").waitFor({ timeout: 10_000 });
        await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 10_000 });
        await until(async () => reads, (n) => n === 1, "first GET /settings to be held");

        await page.getByTestId("settings-button").click();
        await page.getByTestId("settings-nav-plugins").click();
        const prompt = page.getByTestId("default-plugin-prompt-select");
        await prompt.locator('option[value="prompt.fake-template"]').waitFor({ state: "attached", timeout: 10_000 });
        await prompt.selectOption("prompt.fake-template");
        await page.getByTestId("default-plugins-save").click();
        await until(
          async () => (await call(env.client.api.GET("/settings"))).values["plugins.default.prompt"],
          (v) => v === "prompt.fake-template",
          "the default plugin to be saved in the core",
        );

        release();
        await page.getByTestId("default-plugins-saved").waitFor({ timeout: 10_000 });
        await page.waitForTimeout(300);
        assert.equal(await prompt.inputValue(), "prompt.fake-template", "the saved plugin stayed chosen after the late read");
      } finally {
        await unrouteAndWait(page, release);
        await page.context().close();
        page = undefined;
      }
    });

    test("a failing GET /settings does not close the dock after the user opens it", async () => {
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "ui.assistant.open" } }, body: false as never }));

      page = await openUi(browser, env);
      let reloaded = false;
      let failedReads = 0;
      page.on("framenavigated", (frame) => {
        if (frame === page!.mainFrame()) reloaded = true;
      });
      await page.route(/\/settings$/, async (route) => {
        if (reloaded && route.request().method() === "GET") {
          failedReads += 1;
          await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ error: { type: "InternalError", message: "read failed" } }) });
          return;
        }
        await route.continue();
      });

      try {
        await page.reload();
        await page.getByTestId("no-project").waitFor({ timeout: 10_000 });
        await until(async () => failedReads, (n) => n >= 1, "initial GET /settings to fail");

        await page.getByTestId("assistant-indicator").click();
        await page.getByTestId("assistant-dock").waitFor({ state: "visible", timeout: 10_000 });
        await until(
          async () => (await call(env.client.api.GET("/settings"))).values["ui.assistant.open"],
          (v) => v === true,
          "ui.assistant.open to be saved in the core",
        );

        // Wait past TanStack Query's retry window (~1s) to verify the failed read does not revert the dock.
        await page.waitForTimeout(1_500);
        assert.equal(await page.getByTestId("assistant-dock").isVisible(), true, "the dock stayed open when GET /settings failed");
      } finally {
        await unrouteAndWait(page);
        await page.context().close();
        page = undefined;
      }
    });
  });
}
