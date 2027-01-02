// The shell's theme helpers without Electron: the stored setting read at startup and the window's background.
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, test } from "node:test";
import { THEME_BACKGROUND, readInitialTheme, settingsPath, windowBackground } from "../../src/theme.ts";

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
