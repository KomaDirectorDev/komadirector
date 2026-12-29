// Runs the shared shell contract suite against the real Electron shell (Playwright's Electron driver).
// The window is shown inactive off screen (KOMADIRECTOR_TEST=1): it never takes focus.
import { contractSuite, type Recorder } from "@komadirector/shell-contract/testing";
import type { BridgeResult, Json } from "@komadirector/shell-contract";
import { disabledMenu } from "./app-driver.ts";
import { launch } from "./launch.ts";

type Bridge = { invoke(c: string, a: Json): Promise<BridgeResult>; listen(e: string, h: (p: Json) => void): () => void };
type TestWindow = Window & { komaDirectorShell: Bridge; __recorders?: Record<string, { seen: Json[]; off: () => void }> };

contractSuite("electron", async () => {
  const { app, page, close } = await launch();
  // Record reveals and opens instead of starting the OS file manager or another app.
  await app.evaluate(({ shell }) => {
    const g = globalThis as { __revealed?: string[]; __opened?: string[] };
    g.__revealed = [];
    g.__opened = [];
    shell.showItemInFolder = (p: string) => void g.__revealed!.push(p);
    shell.openPath = async (p: string) => (g.__opened!.push(p), "");
  });
  let recorders = 0;
  return {
    kind: "electron",
    invoke: async (command, args) =>
      (await page.evaluate(
        ([c, a]: [string, unknown]) => (window as unknown as TestWindow).komaDirectorShell.invoke(c, a as Json),
        [command, args] as [string, unknown],
      )) as BridgeResult,
    async record(event): Promise<Recorder> {
      const id = `r${recorders++}`;
      await page.evaluate(
        ([id, event]) => {
          const w = window as unknown as TestWindow;
          const seen: Json[] = [];
          w.__recorders ??= {};
          w.__recorders[id] = { seen, off: w.komaDirectorShell.listen(event, (p) => seen.push(p)) };
        },
        [id, event] as const,
      );
      return {
        payloads: () => page.evaluate((id) => [...(window as unknown as TestWindow).__recorders![id]!.seen], id),
        stop: () => page.evaluate((id) => (window as unknown as TestWindow).__recorders![id]!.off(), id),
      };
    },
    stubOpenDialog: (paths) =>
      app.evaluate(({ dialog }, paths) => {
        dialog.showOpenDialog = (async () => ({ canceled: paths === null, filePaths: paths ?? [] })) as typeof dialog.showOpenDialog;
      }, paths),
    stubSaveDialog: (p) =>
      app.evaluate(({ dialog }, p) => {
        dialog.showSaveDialog = (async () => ({ canceled: p === null, filePath: p ?? "" })) as typeof dialog.showSaveDialog;
      }, p),
    async dropFiles(paths) {
      // A file input gives the page real File objects backed by these paths; drop them on the window.
      await page.evaluate(() => {
        const input = document.createElement("input");
        input.type = "file";
        input.multiple = true;
        input.id = "__drop";
        input.style.display = "none";
        document.body.append(input);
      });
      await page.setInputFiles("#__drop", paths);
      await page.evaluate(() => {
        const input = document.getElementById("__drop") as HTMLInputElement;
        const data = new DataTransfer();
        for (const file of input.files ?? []) data.items.add(file);
        document.body.dispatchEvent(new DragEvent("drop", { dataTransfer: data, bubbles: true, cancelable: true }));
        input.remove();
      });
    },
    clickMenu: (command) =>
      app.evaluate(({ Menu, BrowserWindow }, id) => {
        const item = Menu.getApplicationMenu()?.getMenuItemById(id);
        if (!item) throw new Error(`no menu item ${id}`);
        item.click(undefined, BrowserWindow.getAllWindows()[0]);
      }, command),
    disabledMenu: () => disabledMenu(app),
    windowTitle: () => app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]?.getTitle() ?? ""),
    windowTheme: () => app.evaluate(({ nativeTheme }) => nativeTheme.themeSource),
    async revealed() {
      return app.evaluate(() => (globalThis as { __revealed?: string[] }).__revealed ?? []);
    },
    async opened() {
      return app.evaluate(() => (globalThis as { __opened?: string[] }).__opened ?? []);
    },
    close,
  };
});
