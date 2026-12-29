/**
 * The render.webcodecs runtime in a packaged app.
 *
 * The plugin starts `electron <entry> --request <file>` (or `--probe`). A packaged app has no
 * separate Electron: its own executable runs the renderer. Its fuses load only the app's own
 * app.asar (`onlyLoadAppFromAsar`), so the executable cannot be pointed at another script; instead
 * the packaged app's entry (`entry.ts`) sees the renderer's entry as the first argument and loads
 * the renderer instead of the shell.
 *
 * The renderer ships unpacked from the asar (`resources/app.asar.unpacked/render-webcodecs/dist`),
 * so the plugin, which runs in the Python core, can check that the file exists; the shell passes
 * both paths to the core in the plugin's environment variables.
 */
import path from "node:path";

/** The plugin's environment variables (`plugins/webcodecs`, `ELECTRON_ENV` and `ENTRY_ENV`). */
export const WEBCODECS_ELECTRON_ENV = "KOMADIRECTOR_WEBCODECS_ELECTRON";
/** Environment variable pointing to the WebCodecs renderer entry script. */
export const WEBCODECS_ENTRY_ENV = "KOMADIRECTOR_WEBCODECS_ENTRY";

/** Where a packaged app keeps the renderer's main script. */
export function packagedRenderEntry(resourcesPath: string): string {
  return path.join(resourcesPath, "app.asar.unpacked", "render-webcodecs", "dist", "main.cjs");
}

/** What the core needs to find the renderer in a packaged app. */
export function packagedRenderEnv(execPath: string, resourcesPath: string): Record<string, string> {
  return { [WEBCODECS_ELECTRON_ENV]: execPath, [WEBCODECS_ENTRY_ENV]: packagedRenderEntry(resourcesPath) };
}

/** Whether the process was started to run the renderer: its first argument is the renderer's entry. */
export function isRenderInvocation(
  argv: readonly string[],
  renderEntry: string,
  platform: NodeJS.Platform = process.platform,
): boolean {
  const first = argv[1];
  if (!first || !path.isAbsolute(first)) return false;
  const a = path.resolve(first);
  const b = path.resolve(renderEntry);
  return platform === "win32" || platform === "darwin" ? a.toLowerCase() === b.toLowerCase() : a === b;
}
