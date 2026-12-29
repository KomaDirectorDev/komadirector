// Loaded into an Electron main process under test before the app (`electron -r <this, bundled> <app>`, see
// native-dialogs.ts), so from its first line on no native dialog can appear on the screen of the machine
// that runs the tests. Moving the app's window off screen does not move its dialogs.
//
// Every dialog of Electron ends in this one binding: the app's own (`dialog.show*`), a page's `confirm` and
// `alert`, and the error box of an uncaught exception. A test that answers a dialog replaces `dialog.show*`
// above it, as before, and never gets here. A dialog no test answers is cancelled and reported.
import { appendFileSync, writeSync } from "node:fs";
import { type DialogBinding, replaceDialogs } from "./native-dialogs-stand-in.ts";
import { DIALOG_FILE_ENV, DIALOG_LINE, PAGE_DIALOG_WAIT_ENV } from "./native-dialogs.ts";

const print = (line: string): void => {
  try {
    writeSync(2, `${line}\n`);
  } catch {
    // nobody reads stderr any more
  }
};
const file = process.env[DIALOG_FILE_ENV];

try {
  const { _linkedBinding } = process as unknown as { _linkedBinding(name: string): DialogBinding };
  replaceDialogs(_linkedBinding.call(process, "electron_browser_dialog"), {
    platform: process.platform,
    pageWait: Number(process.env[PAGE_DIALOG_WAIT_ENV] ?? 10_000),
    report(dialog) {
      const line = JSON.stringify(dialog);
      // The file first: the line on stderr makes the test read it (DialogGuard.watch).
      if (file) appendFileSync(file, `${line}\n`);
      print(DIALOG_LINE + line);
    },
  });
} catch (error) {
  // Not thrown: Electron would show that in the very error box this file keeps away.
  print(`native-dialogs: this Electron's dialogs are not the ones test/native-dialogs-stand-in.ts replaces (${String(error)})`);
  process.exit(1);
}
