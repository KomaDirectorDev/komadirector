// The stand-in for Electron's dialogs against the binding of each platform, without Electron.
import assert from "node:assert/strict";
import { test } from "node:test";
import { type DialogBinding, replaceDialogs } from "./native-dialogs-stand-in.ts";
import type { NativeDialog } from "./native-dialogs.ts";

/** What Electron 45 registers in `electron_api_dialog.cc`. */
const EVERYWHERE = [
  "showMessageBoxSync", "showMessageBox", "_closeMessageBox", "showErrorBox",
  "showOpenDialogSync", "showOpenDialog", "showSaveDialogSync", "showSaveDialog",
];
const BINDINGS: [NodeJS.Platform, string[]][] = [
  ["win32", [...EVERYWHERE, "showCertificateTrustDialog"]],
  ["darwin", [...EVERYWHERE, "showCertificateTrustDialog"]],
  ["linux", EVERYWHERE],
];

const real = () => assert.fail("a real dialog was opened");
const bindingWith = (names: string[]): DialogBinding => Object.fromEntries(names.map((name) => [name, real]));

for (const [platform, names] of BINDINGS) {
  test(`${platform}: every dialog is replaced, cancelled and reported`, async () => {
    const reports: NativeDialog[] = [];
    const binding = bindingWith(names);
    replaceDialogs(binding, { platform, pageWait: 10, report: (dialog) => reports.push(dialog) });
    const call = (name: string, ...args: unknown[]) => (binding[name] as (...args: unknown[]) => unknown)(...args);
    for (const name of names) if (name !== "showErrorBox") await call(name, { message: name, cancelId: 1, buttons: ["Yes", "Later"] });
    call("showErrorBox", "Broken", "details");
    assert.deepEqual(reports.map((r) => r.kind).sort(), names.filter((name) => name !== "_closeMessageBox").sort());
    assert.equal(reports.find((r) => r.kind === "showMessageBox")?.answer, "Later");
  });

  test(`${platform}: a dialog that should be there but is not, or is not known, is refused`, () => {
    const options = { platform, pageWait: 10, report: () => undefined };
    for (const name of names) {
      const binding = bindingWith(names.filter((other) => other !== name));
      assert.throws(() => replaceDialogs(binding, options), new RegExp(`unknown: none; missing: ${name}$`));
      assert.ok(Object.values(binding).every((f) => f === real), "nothing is replaced");
    }
    assert.throws(() => replaceDialogs(bindingWith([...names, "showNewDialog"]), options), /unknown: showNewDialog; missing: none/);
  });
}
