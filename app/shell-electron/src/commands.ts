// Main-process handlers for the shell contract's commands. Plumbing only (rule 6):
// anything that is not native UI, launching or plumbing belongs in the core.
import { type CommandArgs, type CommandHandlers, type RenderedProject, type SecretsHandOver, ShellError, secretsStatus } from "@komadirector/shell-contract";
import { type BrowserWindow, Menu, app, dialog, nativeTheme, shell } from "electron";
import { existsSync, mkdirSync } from "node:fs";
import { join } from "node:path";
import type { CoreProcess } from "./core.ts";
import { type FileLogger, writeRendererRecord } from "./log.ts";
import { setMenuDisabled } from "./menu.ts";
import type { SecretStore } from "./secrets.ts";
import { windowBackground } from "./theme.ts";
import type { Updates } from "./updates.ts";

export interface Secrets {
  store: SecretStore;
  handOver: SecretsHandOver;
}

/** Hands the changed secrets to a running core; the change is saved even when that fails. */
async function syncSecrets(secrets: Secrets): Promise<void> {
  try {
    await secrets.handOver.sync();
  } catch (e) {
    const why = e instanceof Error ? e.message : "the hand-over failed";
    throw new ShellError("Failed", `Saved, but ${why}. The core gets it when it starts again.`);
  }
}

/**
 * The Electron shell's handlers for every shell contract command, over the core process, updates,
 * the encrypted secret store and the app log (`log.write` writes renderer records through
 * `writeRendererRecord`). `onRendered` hears the project the UI reports with its title: the close
 * question compares it with the core's announcement.
 */
export function createHandlers(
  getWindow: () => BrowserWindow | null,
  core: CoreProcess,
  updates: Updates,
  secrets: Secrets,
  log: { logger: FileLogger; diagnostic: () => boolean; refreshDiagnostic: () => Promise<boolean> },
  onRendered: (project: RenderedProject) => void = () => {},
  onCloseAnswer: (answer: CommandArgs<"window.closeAnswer">) => void = () => {},
): CommandHandlers {
  const { logger } = log;
  const status = async () => secretsStatus(secrets.store.available, await secrets.store.stored());
  const window = (): BrowserWindow => {
    const win = getWindow();
    if (!win) throw new ShellError("Failed", "no window");
    return win;
  };
  // Not static imports of the functions: tests replace dialog and shell methods from outside.
  return {
    "app.info": () => ({ name: app.getName(), version: app.getVersion(), platform: process.platform, shell: "electron" }),
    "core.status": () => core.status,
    "core.restart": (args) => {
      if (updates.status.state === "installing") throw new ShellError("Failed", "An update is being installed.");
      // The opening the user asked in, compared with the live core's: null only for a recovery restart.
      return core.restart(args?.opening);
    },
    "dialog.open": async ({ kind, title, multiple, filters, defaultPath }) => {
      const properties: ("openFile" | "openDirectory" | "multiSelections")[] = [kind === "directory" ? "openDirectory" : "openFile"];
      if (multiple) properties.push("multiSelections");
      const result = await dialog.showOpenDialog(window(), {
        properties,
        ...(title !== undefined && { title }),
        ...(filters !== undefined && { filters }),
        ...(defaultPath !== undefined && { defaultPath }),
      });
      return { paths: result.canceled ? [] : result.filePaths };
    },
    "dialog.save": async ({ title, filters, defaultPath, defaultName }) => {
      const suggested =
        defaultName === undefined ? defaultPath : defaultPath === undefined ? defaultName : join(defaultPath, defaultName);
      const result = await dialog.showSaveDialog(window(), {
        ...(title !== undefined && { title }),
        ...(filters !== undefined && { filters }),
        ...(suggested !== undefined && { defaultPath: suggested }),
      });
      return { path: result.canceled || !result.filePath ? null : result.filePath };
    },
    "path.reveal": ({ path }) => {
      if (!existsSync(path)) throw new ShellError("Failed", `no such file or folder: ${path}`);
      shell.showItemInFolder(path);
      return null;
    },
    "path.open": async ({ path }) => {
      if (!existsSync(path)) throw new ShellError("Failed", `no such file or folder: ${path}`);
      const error = await shell.openPath(path);
      if (error) throw new ShellError("Failed", error);
      return null;
    },
    "window.setTitle": ({ title, project }) => {
      window().setTitle(title);
      if (project !== undefined) onRendered(project);
      return null;
    },
    "window.closeAnswer": (answer) => {
      onCloseAnswer(answer);
      return null;
    },
    // Through the window's own `close`, which asks the page again: the page never closes it past those checks.
    "window.close": () => {
      window().close();
      return null;
    },
    "menu.setDisabled": ({ commands }) => {
      setMenuDisabled(Menu.getApplicationMenu(), commands);
      logger.for("menu").debug(`disabled items: ${commands.join(", ") || "none"}`);
      return null;
    },
    "window.setTheme": ({ theme }) => {
      nativeTheme.themeSource = theme;
      const win = getWindow();
      if (win && !win.isDestroyed()) win.setBackgroundColor(windowBackground(nativeTheme.shouldUseDarkColors));
      return null;
    },
    "update.status": () => updates.status,
    "update.check": () => updates.check(),
    "update.download": () => updates.download(),
    "update.apply": ({ hasUnsavedChanges, opening }) => updates.apply(hasUnsavedChanges, opening),
    // No command returns a secret's value.
    "secrets.status": () => status(),
    "secrets.set": async ({ name, value }) => {
      await secrets.store.set(name, value);
      await syncSecrets(secrets);
      return status();
    },
    "secrets.clear": async ({ name }) => {
      await secrets.store.clear(name);
      await syncSecrets(secrets);
      return status();
    },
    // The UI's records: by default the closed event and its typed fields in the shell's words;
    // the free fields only in diagnostic mode (`rendererRecord`). The logger adds the time and redacts.
    "log.write": (args) => {
      writeRendererRecord(logger, args, log.diagnostic());
      return null;
    },
    // Read the stored setting again at once, so the answer is the mode the shell writes with from now on.
    "log.mode": async () => ({ diagnostic: await log.refreshDiagnostic() }),
    "log.openFolder": async () => {
      mkdirSync(logger.dir, { recursive: true });
      const error = await shell.openPath(logger.dir);
      if (error) throw new ShellError("Failed", error);
      return null;
    },
  };
}
