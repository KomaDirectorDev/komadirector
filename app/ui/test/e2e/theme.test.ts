// Theme setting in a browser: Default (follow OS, including live OS changes), Light, Dark,
// persisted in the core's app settings (ui.theme, never web storage), tested in Chromium and WebKit.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, leavePage, openUi, saveOnFailure, startEnv, unrouteAndWait } from "./harness.ts";

const LIGHT_BG = "rgb(244, 244, 245)";
const DARK_BG = "rgb(27, 27, 30)";

async function themeState(page: Page) {
  return page.evaluate(() => {
    const root = document.documentElement;
    const rootStyle = getComputedStyle(root);
    const bodyStyle = getComputedStyle(document.body);
    return {
      attr: root.getAttribute("data-theme"),
      colorScheme: rootStyle.colorScheme,
      bodyBg: bodyStyle.backgroundColor,
      shellTheme: (globalThis as unknown as { __komaDirectorMockDriver?: { theme: string } }).__komaDirectorMockDriver?.theme ?? null,
    };
  });
}

async function waitThemeSetting(env: Env, expected: string): Promise<void> {
  const deadline = Date.now() + 5_000;
  for (;;) {
    const settings = await call(env.client.api.GET("/settings"));
    if (settings.values["ui.theme"] === expected) return;
    if (Date.now() > deadline) throw new Error(`ui.theme did not become ${expected}; got ${JSON.stringify(settings.values["ui.theme"])}`);
    await new Promise((r) => setTimeout(r, 80));
  }
}

async function selectTheme(page: Page, id: "system" | "light" | "dark"): Promise<void> {
  const dialog = page.getByTestId("settings-dialog");
  if (!(await dialog.isVisible())) {
    await page.getByTestId("settings-button").click();
    await dialog.waitFor({ state: "visible" });
  }
  // The dialog opens on Connections; the theme is under General.
  await page.getByTestId("settings-nav-general").click();
  await page.getByTestId(`theme-${id}`).click();
}

for (const name of browserNames) {
  describe(`theme (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `theme (${name})`));

    before(async () => {
      env = await startEnv();
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("settings-button").waitFor();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("Default follows the OS, including a live OS color-scheme change", async () => {
      await page.emulateMedia({ colorScheme: "light" });
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
      let state = await themeState(page);
      assert.equal(state.attr, null);
      assert.equal(state.bodyBg, LIGHT_BG);
      assert.equal(state.shellTheme, "system");

      // Live OS switch to dark while theme is Default (system).
      await page.emulateMedia({ colorScheme: "dark" });
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);
      state = await themeState(page);
      assert.equal(state.attr, null);
      assert.equal(state.bodyBg, DARK_BG);

      // Live OS switch back to light.
      await page.emulateMedia({ colorScheme: "light" });
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
    });

    test("Dark ignores OS light, persists in core settings, and survives a reload", async () => {
      await page.emulateMedia({ colorScheme: "light" });
      await selectTheme(page, "dark");
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);

      const state = await themeState(page);
      assert.equal(state.attr, "dark");
      assert.equal(state.colorScheme, "dark");
      assert.equal(state.bodyBg, DARK_BG);
      assert.equal(state.shellTheme, "dark");
      assert.equal(await page.getByTestId("theme-dark").getAttribute("aria-pressed"), "true");

      await waitThemeSetting(env, "dark");
      assert.equal(await page.evaluate(() => localStorage.length), 0, "nothing in web storage");

      // Survives reload (simulated restart) while OS stays light.
      await page.reload();
      await page.getByTestId("settings-button").waitFor();
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);
      const afterReload = await themeState(page);
      assert.equal(afterReload.attr, "dark");
      assert.equal(afterReload.bodyBg, DARK_BG);
      assert.equal(afterReload.shellTheme, "dark");
    });

    test("Light ignores OS dark, persists in core settings, and survives a reload", async () => {
      await page.emulateMedia({ colorScheme: "dark" });
      await selectTheme(page, "light");
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);

      const state = await themeState(page);
      assert.equal(state.attr, "light");
      assert.equal(state.colorScheme, "light");
      assert.equal(state.bodyBg, LIGHT_BG);
      assert.equal(state.shellTheme, "light");
      assert.equal(await page.getByTestId("theme-light").getAttribute("aria-pressed"), "true");

      await waitThemeSetting(env, "light");
      assert.equal(await page.evaluate(() => localStorage.length), 0, "nothing in web storage");

      await page.reload();
      await page.getByTestId("settings-button").waitFor();
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
      const afterReload = await themeState(page);
      assert.equal(afterReload.attr, "light");
      assert.equal(afterReload.bodyBg, LIGHT_BG);
      assert.equal(afterReload.shellTheme, "light");
    });

    test("switching back to Default follows the OS again", async () => {
      await page.emulateMedia({ colorScheme: "dark" });
      await selectTheme(page, "system");
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);

      let state = await themeState(page);
      assert.equal(state.attr, null);
      assert.equal(state.bodyBg, DARK_BG);
      assert.equal(state.shellTheme, "system");
      await waitThemeSetting(env, "system");

      await page.emulateMedia({ colorScheme: "light" });
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
      state = await themeState(page);
      assert.equal(state.bodyBg, LIGHT_BG);
    });

    test("failed PUT rolls back the theme and shows an error message", async () => {
      await page.emulateMedia({ colorScheme: "light" });
      await selectTheme(page, "light");
      await waitThemeSetting(env, "light");
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);

      // Fail the next PUT /settings/values/ui.theme request with a core error body.
      const urlPattern = "**/settings/values/ui.theme";
      await page.route(urlPattern, async (route) => {
        if (route.request().method() === "PUT") {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ error: { type: "SettingsError", message: "disk full" } }),
          });
          return;
        }
        await route.continue();
      });

      try {
        await selectTheme(page, "dark");
        await page.getByTestId("theme-error").filter({ hasText: /disk full/ }).waitFor();
        // Rolled back to Light.
        await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
        const state = await themeState(page);
        assert.equal(state.attr, "light");
        assert.equal(state.bodyBg, LIGHT_BG);
        assert.equal(state.shellTheme, "light");
        assert.equal(await page.getByTestId("theme-light").getAttribute("aria-pressed"), "true");
      } finally {
        await unrouteAndWait(page);
      }

      // Next successful click clears the error.
      await selectTheme(page, "dark");
      await page.getByTestId("theme-error").waitFor({ state: "detached" });
      await waitThemeSetting(env, "dark");
    });

    test("the next PUT waits for an earlier one, and that one failing leaves no stale error", async () => {
      await page.emulateMedia({ colorScheme: "light" });
      await selectTheme(page, "system");
      await waitThemeSetting(env, "system");

      let releaseFirst!: () => void;
      const firstHeld = new Promise<void>((resolve) => {
        releaseFirst = resolve;
      });
      let firstReceived!: () => void;
      const onFirstReceived = new Promise<void>((resolve) => {
        firstReceived = resolve;
      });
      let firstFulfilled!: () => void;
      const onFirstFulfilled = new Promise<void>((resolve) => {
        firstFulfilled = resolve;
      });

      const urlPattern = "**/settings/values/ui.theme";
      let putCount = 0;
      await page.route(urlPattern, async (route) => {
        if (route.request().method() === "PUT") {
          putCount += 1;
          if (putCount === 1) {
            firstReceived();
            await firstHeld;
            await route.fulfill({
              status: 500,
              contentType: "application/json",
              body: JSON.stringify({ error: { type: "SettingsError", message: "stale failure" } }),
            });
            firstFulfilled();
            return;
          }
        }
        await route.continue();
      });

      try {
        // Click Dark (PUT held to fail later), then Light: it shows at once but waits.
        await selectTheme(page, "dark");
        await onFirstReceived;
        await selectTheme(page, "light");
        await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
        await page.waitForTimeout(200);
        assert.equal(putCount, 1, "Light is not sent before Dark is answered");

        // Now fail the Dark PUT: Light goes out and is saved.
        releaseFirst();
        await onFirstFulfilled;
        await waitThemeSetting(env, "light");
        await page.waitForTimeout(200);

        assert.equal(await page.getByTestId("theme-error").count(), 0, "stale error must not appear");
        const state = await themeState(page);
        assert.equal(state.attr, "light");
        assert.equal(state.bodyBg, LIGHT_BG);
        assert.equal(state.shellTheme, "light");
      } finally {
        await unrouteAndWait(page, releaseFirst);
      }
    });

    test("an earlier failed PUT does not roll back a newer click of the same value", async () => {
      await page.emulateMedia({ colorScheme: "light" });
      await selectTheme(page, "light");
      await waitThemeSetting(env, "light");
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);

      let releaseFirst!: () => void;
      const firstHeld = new Promise<void>((resolve) => {
        releaseFirst = resolve;
      });
      let firstReceived!: () => void;
      const onFirstReceived = new Promise<void>((resolve) => {
        firstReceived = resolve;
      });
      let firstFulfilled!: () => void;
      const onFirstFulfilled = new Promise<void>((resolve) => {
        firstFulfilled = resolve;
      });
      let releaseThird!: () => void;
      const thirdHeld = new Promise<void>((resolve) => {
        releaseThird = resolve;
      });
      let thirdReceived!: () => void;
      const onThirdReceived = new Promise<void>((resolve) => {
        thirdReceived = resolve;
      });

      const urlPattern = "**/settings/values/ui.theme";
      let putCount = 0;
      await page.route(urlPattern, async (route) => {
        if (route.request().method() === "PUT") {
          putCount += 1;
          if (putCount === 1) {
            firstReceived();
            await firstHeld;
            await route.fulfill({
              status: 500,
              contentType: "application/json",
              body: JSON.stringify({ error: { type: "SettingsError", message: "first dark failed" } }),
            });
            firstFulfilled();
            return;
          }
          if (putCount === 3) {
            thirdReceived();
            await thirdHeld;
          }
        }
        await route.continue();
      });

      try {
        // Dark (held to fail) -> Light -> Dark (held pending) wait their turn.
        await selectTheme(page, "dark");
        await onFirstReceived;
        await selectTheme(page, "light");
        await selectTheme(page, "dark");
        await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);

        // Observe any attribute flicker on <html> while PUT fails and PUT is still pending.
        await page.evaluate(() => {
          const observed: (string | null)[] = [];
          const observer = new MutationObserver(() => {
            observed.push(document.documentElement.getAttribute("data-theme"));
          });
          observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
          (globalThis as unknown as { __themeObs?: { observed: (string | null)[]; observer: MutationObserver } }).__themeObs = {
            observed,
            observer,
          };
        });

        releaseFirst();
        await onFirstFulfilled;
        await onThirdReceived;
        await page.waitForTimeout(200);

        const observed = await page.evaluate(() => {
          const ref = (globalThis as unknown as { __themeObs?: { observed: (string | null)[]; observer: MutationObserver } }).__themeObs;
          ref?.observer.disconnect();
          return ref?.observed ?? [];
        });
        assert.deepEqual(observed, [], "earlier failed PUT must not roll back newer Dark click");
        assert.equal(await page.getByTestId("theme-error").count(), 0, "stale error must not appear");
        const midState = await themeState(page);
        assert.equal(midState.attr, "dark");
        assert.equal(midState.bodyBg, DARK_BG);

        // Let PUT finish and verify Dark is saved.
        releaseThird();
        await waitThemeSetting(env, "dark");
        assert.equal(await page.getByTestId("theme-error").count(), 0);
      } finally {
        await unrouteAndWait(page, [releaseFirst, releaseThird]);
      }
    });

    test("the last of several quick clicks is the one kept, also when the first request is slow", async () => {
      await selectTheme(page, "system");
      await waitThemeSetting(env, "system");
      // The first PUT reaches the core late. Before: the next ones overtook it, and Dark was kept for good.
      let release!: () => void;
      const slow = new Promise<void>((resolve) => {
        release = resolve;
      });
      const sent: string[] = [];
      const urlPattern = "**/settings/values/ui.theme";
      await page.route(urlPattern, async (route) => {
        if (route.request().method() === "PUT") {
          sent.push(route.request().postData() ?? "");
          if (sent.length === 1) await slow;
        }
        await route.continue();
      });
      const answered = page.waitForResponse((r) => r.request().method() === "PUT" && r.request().postData() === JSON.stringify("light"));
      answered.catch(() => undefined);
      try {
        await selectTheme(page, "dark");
        await selectTheme(page, "system");
        await selectTheme(page, "light");
        assert.equal((await themeState(page)).attr, "light", "the last click shows at once");
        await page.waitForTimeout(300); // time for a request that does not wait to reach the core
        release();
        await answered;
        await page.waitForTimeout(300);
        assert.deepEqual(sent, ["dark", "system", "light"].map((v) => JSON.stringify(v)), "sent in the order of the clicks");
        await waitThemeSetting(env, "light");
        assert.equal((await themeState(page)).attr, "light");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("closing right after a click waits until the setting is saved", async () => {
      // The core can have Light from the test before, so its value does not tell that this click was answered.
      const answered = page.waitForResponse((r) => r.url().endsWith("/settings/values/ui.theme") && r.request().method() === "PUT");
      answered.catch(() => undefined);
      await selectTheme(page, "light");
      await answered;
      let release!: () => void;
      const slow = new Promise<void>((resolve) => {
        release = resolve;
      });
      const urlPattern = "**/settings/values/ui.theme";
      await page.route(urlPattern, async (route) => {
        if (route.request().method() === "PUT") await slow;
        await route.continue();
      });
      /** Whether the page holds the window back, and lets it go only after a wait. */
      const held = () => page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", { cancelable: true })));
      try {
        // The page handles the answer a moment after it arrived.
        for (const deadline = Date.now() + 5_000; await held(); await page.waitForTimeout(50)) {
          assert.ok(Date.now() < deadline, "nothing is on its way, so the page lets the window close");
        }
        await selectTheme(page, "dark");
        assert.equal(await held(), true, "the page asks for time");
        await page.evaluate(() => {
          const g = globalThis as unknown as { __closed: boolean | undefined; __komaDirectorMockDriver: { closeWindow(): Promise<{ proceed: boolean }> } };
          g.__closed = undefined;
          void g.__komaDirectorMockDriver.closeWindow().then(({ proceed }) => (g.__closed = proceed));
        });
        const closed = () => page.evaluate(() => (globalThis as unknown as { __closed?: boolean }).__closed);
        await page.waitForTimeout(300);
        assert.equal(await closed(), undefined, "the window waits for the setting");
        release();
        await page.waitForFunction(() => (globalThis as unknown as { __closed?: boolean }).__closed === true);
        assert.equal((await call(env.client.api.GET("/settings"))).values["ui.theme"], "dark", "saved before the window closes");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("clicking a theme before /settings finishes loading is not lost", async () => {
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "ui.theme" } }, body: "light" as never }));

      // Hold the initial GET /settings response until after the user clicks Dark.
      let releaseGet!: () => void;
      const getHeld = new Promise<void>((resolve) => {
        releaseGet = resolve;
      });
      let heldOnce = false;
      const settingsUrl = "**/settings";
      const load = await leavePage(page); // the page before must not send the read that is held
      await page.route(settingsUrl, async (route) => {
        if (route.request().method() === "GET" && !heldOnce) {
          heldOnce = true;
          await getHeld;
        }
        await route.continue();
      });

      try {
        await load();
        await page.getByTestId("settings-button").waitFor();
        await selectTheme(page, "dark");
        await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);
        await waitThemeSetting(env, "dark");
      } finally {
        await unrouteAndWait(page, releaseGet);
      }

      const state = await themeState(page);
      assert.equal(state.attr, "dark");
      assert.equal(state.bodyBg, DARK_BG);
      assert.equal(state.shellTheme, "dark");
    });

    test("an invalid stored ui.theme falls back to Default (follow OS)", async () => {
      await call(env.client.api.PUT("/settings/values/{key}", { params: { path: { key: "ui.theme" } }, body: "sepia" as never }));
      await page.emulateMedia({ colorScheme: "dark" });
      await page.reload();
      await page.getByTestId("settings-button").waitFor();
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, DARK_BG);

      await page.getByTestId("settings-button").click();
      await page.getByTestId("settings-dialog").waitFor({ state: "visible" });
      assert.equal(await page.getByTestId("theme-system").getAttribute("aria-pressed"), "true");

      let state = await themeState(page);
      assert.equal(state.attr, null);
      assert.equal(state.bodyBg, DARK_BG);
      assert.equal(state.shellTheme, "system");

      await page.emulateMedia({ colorScheme: "light" });
      await page.waitForFunction((bg) => getComputedStyle(document.body).backgroundColor === bg, LIGHT_BG);
      state = await themeState(page);
      assert.equal(state.bodyBg, LIGHT_BG);
    });
  });
}
