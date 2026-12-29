// Starts Electron through Playwright and leaves no promise of the start without an owner.
//
// Playwright waits for four lines on the app's error output at once, but until its debugger is connected it handles
// only the first of these promises. An app that ends before that rejects the other three ("Process failed to launch!")
// with nobody to take them. In a test Node then fails the file, also when the test expected the failed start or was
// over; a plain script, such as product-check.ts at night, ends at once. Playwright 1.63 has no way to reach these
// promises and its main branch does the same (2026-12-26), so they are given an owner when they are created.
import { createHook } from "node:async_hooks";
import { type ElectronApplication, _electron } from "playwright-core";

/** The first line of a stack outside Node itself names Playwright's function that waits for a line of output. */
const WAIT = /^\s*at (?:async )?waitForLine \(.*playwright-core/;
/** How many starts are under way; they share one hook. */
let starting = 0;
/** The IDs of the waits. What is derived from one directly, by a `then`, needs an owner too. */
const waits = new Set<number>();
/** While a handler is attached, which creates a promise itself. */
let attaching = false;

const owner = createHook({
  init(id, type, trigger, promise) {
    if (type !== "PROMISE" || attaching) return;
    if (createdByWait()) waits.add(id);
    else if (!waits.has(trigger)) return;
    attaching = true;
    // Only marks it as handled. Whoever waits for it, such as the start itself, still gets the error.
    (promise as Promise<unknown>).catch(() => undefined);
    attaching = false;
  },
});

/** Whether the promise being created is the result of a wait, and not one that the wait uses inside. */
function createdByWait(): boolean {
  const limit = Error.stackTraceLimit;
  Error.stackTraceLimit = 10;
  const lines = (new Error().stack ?? "").split("\n").slice(3); // the message, this function and `init`
  Error.stackTraceLimit = limit;
  return WAIT.test(lines.find((line) => !line.includes("(node:internal/")) ?? "");
}

/** Playwright's `_electron.launch`. A start that fails rejects this promise, and only this one. */
export async function startElectron(options: Parameters<typeof _electron.launch>[0]): Promise<ElectronApplication> {
  if (starting++ === 0) owner.enable();
  try {
    return await _electron.launch(options);
  } finally {
    if (--starting === 0) {
      owner.disable();
      waits.clear();
    }
  }
}
