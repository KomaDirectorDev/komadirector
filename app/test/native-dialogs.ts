/**
 * Keeps native dialogs off the screen in tests and scripts that start Electron: start it with the
 * `args` (in front of the app's path) and `env` of `guardDialogs()`; native-dialogs-preload.ts does the work.
 */
import type { ChildProcess } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

/** A native dialog no test had an answer for: what it said and how it was answered (cancelled). */
export interface NativeDialog {
  kind: string;
  title: string;
  message: string;
  detail: string;
  buttons: string[];
  answer: string;
}

/** Starts the stderr line that reports a `NativeDialog` as JSON. */
export const DIALOG_LINE = "[native dialog cancelled] ";

/** The file the reports are added to, one JSON line each. */
export const DIALOG_FILE_ENV = "KOMADIRECTOR_TEST_DIALOGS_FILE";

/** Milliseconds a page's `confirm` or `alert` waits for the test's answer before it is cancelled (10 s). */
export const PAGE_DIALOG_WAIT_ENV = "KOMADIRECTOR_TEST_PAGE_DIALOG_MS";

let built: Promise<string> | undefined;
let guards = 0;

/** Bundles a module to be loaded with `electron -r`; the file goes away with this process. */
export async function bundleForElectron(entry: string): Promise<string> {
  const { build } = await import("esbuild"); // not needed inside Electron, where the preload imports this file
  const dir = mkdtempSync(path.join(tmpdir(), "komadirector-no-dialogs-"));
  process.once("exit", () => rmSync(dir, { recursive: true, force: true, maxRetries: 5 }));
  const outfile = path.join(dir, `${path.basename(entry, ".ts")}.cjs`);
  await build({
    bundle: true,
    platform: "node",
    format: "cjs",
    external: ["electron", "esbuild"],
    logOverride: { "empty-import-meta": "silent" }, // only this file uses it, in code the preload drops
    entryPoints: [entry],
    outfile,
  });
  return outfile;
}

/** One start of Electron without native dialogs, and the dialogs it cancelled. */
export interface DialogGuard {
  /** Electron's arguments that load the stand-in before the app. A packaged app ignores them. */
  args: string[];
  /** Must be in the app's environment. */
  env: Record<string, string>;
  /** The dialogs no test answered, from the app's first line on; grows while the app runs. */
  cancelled: readonly NativeDialog[];
  /** Follows the app. Dialogs from before this call are not lost: they are read now. */
  watch(child: ChildProcess): void;
  /** Reads what is new, for an app that ended or never got as far as `watch`. */
  read(): void;
}

/**
 * Prepares one start of Electron. Each dialog no test answers goes to the test output, so a test that fails
 * because its dialog was cancelled says so. The bundle is built at the first call: time nothing across it.
 */
export async function guardDialogs(who: string): Promise<DialogGuard> {
  const preload = await (built ??= bundleForElectron(path.join(import.meta.dirname, "native-dialogs-preload.ts")));
  const file = path.join(path.dirname(preload), `dialogs-${++guards}.jsonl`);
  const cancelled: NativeDialog[] = [];
  const read = (): void => {
    let text: string;
    try {
      text = readFileSync(file, "utf8");
    } catch {
      return; // no dialog yet
    }
    for (const line of text.split("\n").slice(cancelled.length, -1)) {
      const dialog = JSON.parse(line) as NativeDialog;
      cancelled.push(dialog);
      const said = [dialog.title, dialog.message, dialog.detail].filter(Boolean).join(" / ");
      console.warn(`${who}: no test answered this native dialog, so it was not shown and got "${dialog.answer}": ${dialog.kind}: ${said}`);
    }
  };
  return {
    args: ["-r", preload],
    env: { [DIALOG_FILE_ENV]: file },
    cancelled,
    read,
    watch(child) {
      child.stderr?.on("data", read); // each report also prints a line there
      child.once("exit", read);
      read();
    },
  };
}
