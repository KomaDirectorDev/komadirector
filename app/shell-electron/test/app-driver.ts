// Drives the built Electron app from tests: test images, stubbed native dialogs, menu clicks,
// real DOM file drops and polling. Shared by app-e2e.test.ts and scenario.test.ts.
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { MenuCommand } from "@komadirector/shell-contract";
import type { ElectronApplication, Page, Route } from "playwright-core";
import { PNG } from "pngjs";
import { fetchRoute } from "../../test/fetch-route.ts";

export async function writeImages(dir: string, count: number, prefix: string): Promise<string[]> {
  await mkdir(dir, { recursive: true });
  const files: string[] = [];
  for (let i = 0; i < count; i++) {
    const png = new PNG({ width: 48, height: 72 });
    const rgb = [(i * 53 + 20) % 256, (i * 97 + 40) % 256, (i * 149 + 60) % 256];
    for (let p = 0; p < 48 * 72; p++) png.data.set([rgb[0]!, rgb[1]!, rgb[2]!, 255], p * 4);
    const file = path.join(dir, `${prefix}${String(i + 1).padStart(3, "0")}.png`);
    await writeFile(file, PNG.sync.write(png));
    files.push(file);
  }
  return files;
}

export function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

export async function until<T>(read: () => Promise<T>, done: (value: T) => boolean, what: string, ms = 15_000): Promise<T> {
  const deadline = Date.now() + ms;
  for (;;) {
    const value = await read();
    if (done(value)) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}; last value: ${JSON.stringify(value)}`);
    await new Promise((r) => setTimeout(r, 80));
  }
}

export async function stubSaveDialog(app: ElectronApplication, filePath: string | null): Promise<void> {
  await app.evaluate(({ dialog }, p) => {
    dialog.showSaveDialog = (async () => ({ canceled: p === null, filePath: p ?? "" })) as typeof dialog.showSaveDialog;
  }, filePath);
}

export async function stubOpenDialog(app: ElectronApplication, paths: string[] | null): Promise<void> {
  await app.evaluate(({ dialog }, p) => {
    dialog.showOpenDialog = (async () => ({ canceled: p === null, filePaths: p ?? [] })) as typeof dialog.showOpenDialog;
  }, paths);
}

export async function clickMenu(app: ElectronApplication, id: string): Promise<void> {
  await app.evaluate(({ Menu, BrowserWindow }, menuId) => {
    const item = Menu.getApplicationMenu()?.getMenuItemById(menuId);
    if (!item) throw new Error(`no menu item ${menuId}`);
    item.click(undefined, BrowserWindow.getAllWindows()[0]);
  }, id);
}

/** The contract's menu items that are disabled now, in `MenuCommand` order. */
export async function disabledMenu(app: ElectronApplication): Promise<MenuCommand[]> {
  return app.evaluate(({ Menu }, ids) => ids.filter((id) => Menu.getApplicationMenu()?.getMenuItemById(id)?.enabled === false), MenuCommand.options);
}

export async function dropFiles(page: Page, paths: string[]): Promise<void> {
  // Hidden file input creates real File objects backed by disk paths so preload's webUtils.getPathForFile runs.
  await page.evaluate(() => {
    const input = document.createElement("input");
    input.type = "file";
    input.multiple = true;
    input.id = "__e2e_drop";
    input.style.display = "none";
    document.body.append(input);
  });
  await page.setInputFiles("#__e2e_drop", paths);
  await page.evaluate(() => {
    const input = document.getElementById("__e2e_drop") as HTMLInputElement;
    const data = new DataTransfer();
    for (const file of input.files ?? []) data.items.add(file);
    document.body.dispatchEvent(new DragEvent("drop", { dataTransfer: data, bubbles: true, cancelable: true }));
    input.remove();
  });
}

/**
 * Holds the next request matching `url` and `method`: `stage` "request" keeps it from the core, "response"
 * lets the core answer and keeps the answer from the page.
 */
export async function hold(page: Page, url: string, method: string, stage: "request" | "response") {
  let release = () => {};
  const gate = new Promise<void>((resolve) => { release = resolve; });
  let reached = () => {};
  const arrived = new Promise<void>((resolve) => { reached = resolve; });
  let used = false;
  const handler = async (route: Route) => {
    if (used || route.request().method() !== method) return route.fallback();
    used = true;
    if (stage === "request") {
      reached();
      await gate;
      await route.continue();
    } else {
      const response = await fetchRoute(route);
      reached();
      await gate;
      await route.fulfill({ response });
    }
    await page.unroute(url, handler);
  };
  await page.route(url, handler);
  return { arrived, release };
}
