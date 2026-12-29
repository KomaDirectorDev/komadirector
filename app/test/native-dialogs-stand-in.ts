// The stand-in for Electron's dialogs, apart from the module that loads it into Electron
// (native-dialogs-preload.ts), so plain Node can test it.
import type { NativeDialog } from "./native-dialogs.ts";

interface Settings {
  /** Set for a dialog that can be closed from outside: Electron does so for a page's `confirm` and `alert`. */
  id?: number;
  window?: { webContents?: { executeJavaScript(code: string): Promise<unknown> } } | null;
  title?: string;
  message?: string;
  detail?: string;
  buttons?: string[];
  cancelId?: number;
}
/** Electron's internal `electron_browser_dialog` binding: a plain object of functions. */
export type DialogBinding = Record<string, (...args: never[]) => unknown>;

/** Functions Electron registers only on some systems (`electron_api_dialog.cc` of Electron 45). */
const ONLY_ON: Record<string, readonly NodeJS.Platform[]> = { showCertificateTrustDialog: ["darwin", "win32"] };

export interface StandInOptions {
  platform: NodeJS.Platform;
  /** Milliseconds a page's `confirm` or `alert` waits for the test's answer before it is cancelled. */
  pageWait: number;
  /** Called for each dialog that was cancelled. */
  report(dialog: NativeDialog): void;
}

/**
 * Replaces every function of `binding`, so no dialog reaches the system. Throws and replaces nothing when
 * the binding is not the one this file knows (a new Electron): a function it has no stand-in for, or one
 * that is missing although this platform has it. An unknown dialog must not reach the screen unnoticed.
 */
export function replaceDialogs(binding: DialogBinding, { platform, pageWait, report }: StandInOptions): void {
  const cancelled = (kind: string, settings: Settings, answer: string): void => {
    const { title = "", message = "", detail = "", buttons = [] } = settings;
    report({ kind, title, message, detail, buttons, answer });
  };

  function cancelBox(kind: string, settings: Settings): { response: number; checkboxChecked: boolean } {
    const response = settings.cancelId ?? 0;
    cancelled(kind, settings, settings.buttons?.[response] ?? "closed");
    return { response, checkboxChecked: false };
  }

  /** Stops the wait of a page dialog, by its ID. */
  const pageDialogs = new Map<number, () => void>();

  const stand: DialogBinding = {
    showMessageBox: (settings: Settings) => {
      const { id } = settings;
      if (id === undefined) return Promise.resolve(cancelBox("showMessageBox", settings));
      // Answering at once would win over the test's own `page.on("dialog")`, so cancel only what nobody answers.
      // Playwright answers the page directly and Electron never hears of it (it left the real box on screen);
      // but the page stands still until then, so it runs this script only once its dialog is answered.
      return new Promise((resolve) => {
        const answered = () => {
          clearTimeout(timer);
          pageDialogs.delete(id);
        };
        const timer = setTimeout(() => {
          pageDialogs.delete(id);
          resolve(cancelBox("page dialog", settings));
        }, pageWait);
        pageDialogs.set(id, answered);
        settings.window?.webContents?.executeJavaScript("0").then(answered, answered);
      });
    },
    _closeMessageBox: (id: number) => pageDialogs.get(id)?.(),
    showMessageBoxSync: (settings: Settings) => cancelBox("showMessageBoxSync", settings).response,
    showErrorBox: (title: string, detail: string) => cancelled("showErrorBox", { title, detail }, "closed"),
    showOpenDialog: (settings: Settings) => {
      cancelled("showOpenDialog", settings, "cancelled");
      return Promise.resolve({ canceled: true, filePaths: [] });
    },
    showOpenDialogSync: (settings: Settings) => cancelled("showOpenDialogSync", settings, "cancelled"),
    showSaveDialog: (settings: Settings) => {
      cancelled("showSaveDialog", settings, "cancelled");
      return Promise.resolve({ canceled: true, filePath: "" });
    },
    showSaveDialogSync: (settings: Settings) => {
      cancelled("showSaveDialogSync", settings, "cancelled");
      return "";
    },
    showCertificateTrustDialog: (settings: Settings) => {
      cancelled("showCertificateTrustDialog", settings, "closed");
      return Promise.resolve();
    },
  };

  const unknown = Object.keys(binding).filter((name) => !(name in stand));
  const missing = Object.keys(stand).filter((name) => typeof binding[name] !== "function" && (ONLY_ON[name]?.includes(platform) ?? true));
  if (unknown.length > 0 || missing.length > 0) throw new Error(`unknown: ${unknown.join(", ") || "none"}; missing: ${missing.join(", ") || "none"}`);
  Object.assign(binding, stand);
}
