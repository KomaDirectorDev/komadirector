// Theme tests for the Electron shell: startup settings read, nativeTheme.themeSource,
// BrowserWindow backgroundColor, persistence across restarts, and live updates.
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { THEME_BACKGROUND, readInitialTheme, settingsPath, windowBackground } from "../src/theme.ts";
import type { Route } from "playwright-core";
import { until } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

describe("electron theme helpers", () => {
  test("settingsPath honours KOMADIRECTOR_CONFIG_DIR and OS conventions", () => {
    assert.equal(settingsPath({ KOMADIRECTOR_CONFIG_DIR: "/tmp/cfg" }, "linux", "/home/u"), path.join("/tmp/cfg", "settings.json"));
    assert.equal(settingsPath({ APPDATA: "C:\\Users\\u\\AppData\\Roaming" }, "win32", "C:\\Users\\u"), path.join("C:\\Users\\u\\AppData\\Roaming", "komadirector", "settings.json"));
    assert.equal(settingsPath({}, "darwin", "/Users/u"), path.join("/Users/u", "Library", "Application Support", "komadirector", "settings.json"));
    assert.equal(settingsPath({ XDG_CONFIG_HOME: "/home/u/.cfg" }, "linux", "/home/u"), path.join("/home/u/.cfg", "komadirector", "settings.json"));
  });

  test("readInitialTheme reads valid ui.theme and falls back to system on anything else", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "komadirector-theme-unit-"));
    try {
      const file = path.join(dir, "settings.json");
      assert.equal(readInitialTheme(file), "system");

      await writeFile(file, JSON.stringify({ version: 1, values: { "ui.theme": "dark" } }));
      assert.equal(readInitialTheme(file), "dark");

      await writeFile(file, JSON.stringify({ version: 1, values: { "ui.theme": "light" } }));
      assert.equal(readInitialTheme(file), "light");

      await writeFile(file, JSON.stringify({ version: 1, values: { "ui.theme": "invalid" } }));
      assert.equal(readInitialTheme(file), "system");

      await writeFile(file, JSON.stringify({ version: 99, values: { "ui.theme": "dark" } }));
      assert.equal(readInitialTheme(file), "system");

      await writeFile(file, "{not json");
      assert.equal(readInitialTheme(file), "system");
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test("windowBackground maps dark/light to the UI palette", () => {
    assert.equal(windowBackground(true), THEME_BACKGROUND.dark);
    assert.equal(windowBackground(false), THEME_BACKGROUND.light);
  });
});

describe("electron theme E2E", () => {
  let configDir: string;
  /** Every start, also one still under way when the test failed: an app nobody closes keeps this file from ending. */
  const starts: Promise<Launched>[] = [];
  let over = false;
  const start = (): Promise<Launched> => {
    // A failure from outside the test's own steps ends the test at once, but its steps go on.
    if (over) throw new Error("the test is over; no app is started any more");
    const app = launch({ KOMADIRECTOR_CONFIG_DIR: configDir });
    starts.push(app);
    return app;
  };

  after(async () => {
    over = true;
    for (const app of await Promise.allSettled(starts)) if (app.status === "fulfilled") await app.value.close();
    if (configDir) await rm(configDir, { recursive: true, force: true, maxRetries: 5 });
  });

  test("UI theme updates nativeTheme and window background and applies before first paint on restart", async () => {
    configDir = await mkdtemp(path.join(tmpdir(), "komadirector-electron-theme-"));
    const first = await start();
    const { app, page } = first;
    await page.getByTestId("settings-button").waitFor({ timeout: 30_000 });

    const nativeState = () =>
      app.evaluate(({ BrowserWindow, nativeTheme }) => ({
        themeSource: nativeTheme.themeSource,
        shouldUseDarkColors: nativeTheme.shouldUseDarkColors,
        backgroundColor: BrowserWindow.getAllWindows()[0]?.getBackgroundColor().toLowerCase() ?? "",
      }));

    // Starts at Default (system).
    assert.equal((await nativeState()).themeSource, "system");

    // Switch to Dark in Settings dialog.
    await page.getByTestId("settings-button").click();
    // The dialog opens on Connections; the theme is under General.
    await page.getByTestId("settings-nav-general").click();
    await page.getByTestId("theme-dark").click();
    await page.waitForFunction(() => document.documentElement.getAttribute("data-theme") === "dark");

    // Wait for Electron main to apply nativeTheme + backgroundColor.
    const deadline = Date.now() + 5_000;
    for (;;) {
      const s = await nativeState();
      if (s.themeSource === "dark" && s.shouldUseDarkColors && s.backgroundColor.endsWith(THEME_BACKGROUND.dark.slice(1))) break;
      if (Date.now() > deadline) throw new Error(`native theme did not become dark: ${JSON.stringify(s)}`);
      await new Promise((r) => setTimeout(r, 50));
    }

    // Switch to Light and verify nativeTheme + backgroundColor follow.
    await page.getByTestId("theme-light").click();
    await page.waitForFunction(() => document.documentElement.getAttribute("data-theme") === "light");
    const lightDeadline = Date.now() + 5_000;
    for (;;) {
      const s = await nativeState();
      if (s.themeSource === "light" && !s.shouldUseDarkColors && s.backgroundColor.endsWith(THEME_BACKGROUND.light.slice(1))) break;
      if (Date.now() > lightDeadline) throw new Error(`native theme did not become light: ${JSON.stringify(s)}`);
      await new Promise((r) => setTimeout(r, 50));
    }

    // The first Dark may be in the file still, so wait for Light: else the check after the restart proves nothing.
    await until(() => Promise.resolve(readInitialTheme(path.join(configDir, "settings.json"))), (t) => t === "light", "light to be saved", 5_000);

    // Back to Dark and quit at once, with the write held up for a moment: closing waits until it is saved.
    const slow = async (route: Route) => {
      await new Promise((resolve) => setTimeout(resolve, 500));
      await route.continue().catch(() => undefined); // first.close() closes the app once the held save finishes
    };
    await page.route("**/settings/values/ui.theme", slow);
    await page.getByTestId("theme-dark").click();
    await first.close();

    // Second launch with the same configDir must already have dark nativeTheme and dark window background at startup.
    const second = await start();
    const startup = await second.app.evaluate(({ BrowserWindow, nativeTheme }) => ({
      themeSource: nativeTheme.themeSource,
      shouldUseDarkColors: nativeTheme.shouldUseDarkColors,
      backgroundColor: BrowserWindow.getAllWindows()[0]?.getBackgroundColor().toLowerCase() ?? "",
    }));
    assert.equal(startup.themeSource, "dark");
    assert.equal(startup.shouldUseDarkColors, true);
    assert.ok(startup.backgroundColor.endsWith(THEME_BACKGROUND.dark.slice(1)), `unexpected startup bg ${startup.backgroundColor}`);

    await second.page.getByTestId("settings-button").waitFor({ timeout: 30_000 });
    await second.page.waitForFunction(() => document.documentElement.getAttribute("data-theme") === "dark");
    assert.equal(await second.page.evaluate(() => getComputedStyle(document.body).backgroundColor), "rgb(27, 27, 30)");
  });
});
