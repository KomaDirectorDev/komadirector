// Whether a quit is told from a request that the app ignored, and from a process that is only slow to go.
// Without an app: the shell's log and the process are stand-ins.
import assert from "node:assert/strict";
import { type TestContext, test } from "node:test";
import { type QuitLimits, quitProgress, waitForQuit } from "../app-quit.ts";

const line = (text: string): string => `2026-12-24T16:15:20.399+09:00 INFO    shell-main main: ${text}\n`;
const READY = line("core ready");
const BEGUN = line("quitting: stopping the core (opening 1f31)");
const OVER = line("core stopped") + line("quitting: core stopped (graceful, 1286 ms)");
const KILLED = line("quitting: the core was killed: still starting, or no graceful exit in time (9000 ms)");
const REFUSED = line("quitting: the core refused the shutdown (stale); the app stays open");

test("a quit counts only when it began after the app was asked", () => {
  const asked = READY.length;
  assert.equal(quitProgress(READY, asked), "ignored");
  assert.equal(quitProgress(READY + BEGUN, asked), "begun");
  assert.equal(quitProgress(READY + BEGUN + line("core stopped"), asked), "begun", "the shell's own line is still to come");
  assert.equal(quitProgress(READY + BEGUN + OVER, asked), "over");
  assert.equal(quitProgress(READY + BEGUN + KILLED, asked), "over");
  assert.equal(quitProgress(READY + BEGUN + REFUSED, asked), "refused");
  // Asked twice: the app quit for the first request, which should have kept it open.
  assert.equal(quitProgress(READY + BEGUN + OVER, (READY + BEGUN + OVER).length), "early");
  assert.equal(quitProgress(READY + BEGUN + OVER, (READY + BEGUN).length), "early", "stopped after the second request, but for the first");
  // A refused quit leaves the app open, and the next one counts.
  assert.equal(quitProgress(READY + BEGUN + REFUSED, (READY + BEGUN + REFUSED).length), "ignored");
  assert.equal(quitProgress(READY + BEGUN + REFUSED + BEGUN + OVER, (READY + BEGUN + REFUSED).length), "over");
});

/** Waits for a stand-in whose log is `log`, which was asked at `asked` and whose process ends after `endsMs`. */
async function wait(t: TestContext, log: string, asked: number, endsMs: number | null, limits: Partial<QuitLimits>): Promise<{ error: string | null; output: string; recorded: boolean }> {
  const output: string[] = [];
  let recorded = false;
  const warn = t.mock.method(console, "warn", (text: string) => void output.push(text));
  const exited = new Promise<void>((resolve) => {
    if (endsMs !== null) setTimeout(resolve, endsMs);
  });
  const state = (): Promise<string> => {
    recorded = true;
    return Promise.resolve("the state");
  };
  const app = { shellLog: () => Promise.resolve(log), state, exited };
  const error = await waitForQuit(app, asked, limits).then(() => null, (e: unknown) => String(e));
  warn.mock.restore();
  return { error, output: output.join("\n"), recorded };
}

test("an app that quits passes in silence", async (t) => {
  assert.deepEqual(await wait(t, READY + BEGUN + OVER, READY.length, 50, {}), { error: null, output: "", recorded: false });
});

test("a process that is slow to go passes with a warning", async (t) => {
  const { error, output, recorded } = await wait(t, READY + BEGUN + OVER, READY.length, 3_000, { slow: 100 }); // far apart, for a busy machine
  assert.equal(error, null);
  assert.match(output, /its process took \d+\.\d s more to go away/);
  assert.equal(recorded, false);
});

test("a request the app ignored fails, with its state read before", async (t) => {
  const { error, output, recorded } = await wait(t, READY, READY.length, null, { quit: 300 });
  assert.match(error!, /the app did not quit: its quit was not over within 0\.3 s \(ignored\)/);
  assert.match(output, /shell log since the app was asked:\n\(nothing\)\nthe state/);
  assert.equal(recorded, true);
});

test("a process that ends without the quit it was asked for fails", async (t) => {
  assert.match((await wait(t, READY, READY.length, 50, {})).error!, /not over when its process ended \(ignored\)/);
  assert.match((await wait(t, READY + BEGUN + OVER, (READY + BEGUN + OVER).length, 50, {})).error!, /\(early\)/);
});

test("a process that never goes fails, and the log since the request is shown", async (t) => {
  const { error, output } = await wait(t, READY + BEGUN + OVER, READY.length, null, { gone: 300 });
  assert.match(error!, /its quit was over, but its process was still there 0\.3 s later/);
  assert.match(output, /core stopped \(graceful, 1286 ms\)\nthe state/);
  assert.doesNotMatch(output, /core ready/);
});
