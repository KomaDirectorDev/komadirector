import { ShellError } from "@komadirector/shell-contract";
import { app, autoUpdater as nativeUpdater } from "electron";
import { autoUpdater } from "electron-updater";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { isLocalTestFeed } from "./update-feed.ts";
import type { UpdateProvider } from "./updates.ts";

interface ElectronUpdates extends UpdateProvider {
  install(onInstallerQuit: () => void): Promise<void>;
}

/**
 * The installer embeds app-update.yml only in signed Windows and notarised macOS release builds,
 * and in the throwaway builds of the local update test (scripts/update-local-test.mts), whose feed
 * is on the loopback interface. A release feed is used only outside test mode, a loopback test
 * feed only in test mode (KOMADIRECTOR_TEST=1); see update-feed.ts.
 */
export function electronUpdates(testMode: boolean): ElectronUpdates | null {
  if (!app.isPackaged || !["win32", "darwin"].includes(process.platform)) return null;
  const configFile = path.join(process.resourcesPath, "app-update.yml");
  if (!existsSync(configFile)) return null;
  if (isLocalTestFeed(readFileSync(configFile, "utf8")) !== testMode) return null;

  autoUpdater.autoDownload = false;
  autoUpdater.autoInstallOnAppQuit = false;
  autoUpdater.autoRunAppAfterInstall = true;
  autoUpdater.allowPrerelease = false;
  autoUpdater.allowDowngrade = false;
  autoUpdater.logger = null;
  // The check/download promises carry failures. Keep an error listener for the install's events.
  autoUpdater.on("error", () => {});

  return {
    async check() {
      const result = await autoUpdater.checkForUpdates();
      const version = result?.updateInfo.version;
      return result?.isUpdateAvailable && version && /^\d+\.\d+\.\d+$/.test(version) ? version : null;
    },
    async download() {
      await autoUpdater.downloadUpdate();
    },
    install(onInstallerQuit) {
      return new Promise<void>((resolve, reject) => {
        const cleanup = () => {
          nativeUpdater.off("before-quit-for-update", onQuit);
          autoUpdater.off("error", onError);
        };
        const onQuit = () => { cleanup(); onInstallerQuit(); resolve(); };
        const onError = () => {
          cleanup();
          reject(new ShellError("Failed", "Could not start the update installer. Try again later."));
        };
        nativeUpdater.once("before-quit-for-update", onQuit);
        autoUpdater.once("error", onError);
        try {
          // Test mode installs silently (no installer window on the test machine), then restarts.
          autoUpdater.quitAndInstall(testMode, true);
        } catch {
          onError();
        }
      });
    },
  };
}
