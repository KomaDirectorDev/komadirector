// Startup theme hint and window background colours for the Electron shell.
// Matches the core's settings folder (`core/src/komadirector/settings.py`) and the UI's `--bg` tokens
// (`app/ui/src/styles.css`) so the window opens in the stored theme without a flash.
import { Theme } from "@komadirector/shell-contract";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";

/** Window background colours matching `--bg` in `app/ui/src/styles.css`. */
export const THEME_BACKGROUND = {
  light: "#f4f4f5",
  dark: "#1b1b1e",
} as const;

export const THEME_SETTING_KEY = "ui.theme";

/** Path to the core's `settings.json`, matching `core/src/komadirector/settings.py`. */
export function settingsPath(
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
  home: string = homedir(),
): string {
  const override = env.KOMADIRECTOR_CONFIG_DIR;
  let dir: string;
  if (override) {
    dir = override;
  } else if (platform === "win32") {
    dir = path.join(env.APPDATA || path.join(home, "AppData", "Roaming"), "komadirector");
  } else if (platform === "darwin") {
    dir = path.join(home, "Library", "Application Support", "komadirector");
  } else {
    dir = path.join(env.XDG_CONFIG_HOME || path.join(home, ".config"), "komadirector");
  }
  return path.join(dir, "settings.json");
}

/**
 * Best-effort read of the stored `ui.theme` before the window is created. The core's `/settings`
 * endpoint remains the source of truth; anything missing or unreadable falls back to `"system"`.
 */
export function readInitialSetting(key: string, file: string = settingsPath()): unknown {
  try {
    const data = JSON.parse(readFileSync(file, "utf8")) as { version?: unknown; values?: Record<string, unknown> };
    if (data?.version === 1 && data.values && typeof data.values === "object") return data.values[key];
  } catch {
    // Missing or unreadable settings fall back to the feature's default.
  }
  return undefined;
}

export function readInitialTheme(file: string = settingsPath()): Theme {
  const parsed = Theme.safeParse(readInitialSetting(THEME_SETTING_KEY, file));
  return parsed.success ? parsed.data : "system";
}

export function windowBackground(shouldUseDarkColors: boolean): string {
  return shouldUseDarkColors ? THEME_BACKGROUND.dark : THEME_BACKGROUND.light;
}
