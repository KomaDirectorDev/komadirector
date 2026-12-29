// The UI's logger: an oversized message is replaced whole, never cut (the shell redacts whole
// records), and an error is sent as its kind only, from a closed set.
import assert from "node:assert/strict";
import { test } from "node:test";
import { MAX_UI_MESSAGE_CHARS, errorKind, fit } from "../../src/shell/log-message.ts";
import { shellNeedsRecheck, showDiagnosticWarning } from "../../src/frame/diagnosticLog.ts";

test("fit keeps a message within the limit and replaces a longer one with its length", () => {
  assert.equal(fit("short"), "short");
  assert.equal(fit("x".repeat(MAX_UI_MESSAGE_CHARS)), "x".repeat(MAX_UI_MESSAGE_CHARS));
  const secret = `token=${"s".repeat(MAX_UI_MESSAGE_CHARS)}`;
  assert.equal(fit(secret), `(a message of ${secret.length} characters, not logged)`);
});

test("errorKind names a known error class and nothing else", () => {
  assert.equal(errorKind(new TypeError("C:\\Users\\x")), "TypeError");
  // The app's error classes set their name (CoreError, ShellError); value imports would pull their
  // packages into this suite's coverage.
  const named = (name: string): Error => Object.assign(new Error("no such folder C:\\Users\\x"), { name });
  assert.equal(errorKind(named("CoreError")), "CoreError");
  assert.equal(errorKind(named("ShellError")), "ShellError");
  assert.equal(errorKind(named("toString")), "other");
  const custom = new Error("private");
  custom.name = "C:\\Users\\x said hi";
  assert.equal(errorKind(custom), "other");
  assert.equal(errorKind("a string reason"), "other");
  assert.equal(errorKind(undefined), "other");
});

test("the diagnostic warning stays up after turning off until both writers confirm (R3-B2)", () => {
  // Just clicked off: the core has not applied it yet, and the shell is unknown.
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: true, shellOn: undefined }), true);
  // The core confirmed; the shell has not answered, or still writes raw text.
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: false, shellOn: undefined }), true);
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: false, shellOn: true }), true);
  // Both confirmed.
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: false, shellOn: false }), false);
  // On, or the core reports it on (another window turned it on), even with a stale shell answer.
  assert.equal(showDiagnosticWarning({ checked: true, coreOn: false, shellOn: false }), true);
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: true, shellOn: false }), true);
});

test("a remounted panel (View › Reload) stays unconfirmed until the shell reports its mode (R3-B2)", () => {
  // Fresh mount: nothing loaded, and no memory of an earlier click. The warning is up.
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: undefined, shellOn: undefined }), true);
  assert.equal(shellNeedsRecheck(undefined, undefined), true);
  // The core stored off, but the shell still writes raw text: the checkbox shows off, the warning
  // stays, and the shell is asked again.
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: false, shellOn: undefined }), true);
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: false, shellOn: true }), true);
  assert.equal(shellNeedsRecheck(false, true), true);
  // The shell matches the core: confirmed, no warning, no more asking.
  assert.equal(shellNeedsRecheck(false, false), false);
  assert.equal(showDiagnosticWarning({ checked: false, coreOn: false, shellOn: false }), false);
  // On in both: confirmed, but the warning shows because the mode is on.
  assert.equal(shellNeedsRecheck(true, true), false);
  assert.equal(showDiagnosticWarning({ checked: true, coreOn: true, shellOn: true }), true);
});
