// The check of the product's compositing (product-check.ts) runs only at night and by hand. What it excuses is
// tried here on made-up results, and its flow on the real app with the suites' own compositing.
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { type FlowTry, flowOnce, judge } from "./product-check.ts";
import type { Start } from "./start-check.ts";

const ready: Start = { mode: "plain", outcome: "ready", ms: 5_000, killed: false };
const frozen: Start = { mode: "plain", outcome: "frozen", ms: 41_000, killed: false, sinceCoreStarting: 40_000 };
const passed: FlowTry = { outcome: "passed", step: "quit" };
const stuck: FlowTry = { outcome: "frozen", step: "start" };

test("starts that all get through give no warning", () => {
  const { failures, warnings, table } = judge({ planned: 2, starts: [ready, ready], flows: [passed] });
  assert.deepEqual([failures, warnings], [[], []]);
  assert.match(table, /^\| start and quit, no debugger \| 2 \| 2 \| 0 \| 0 \|$/m);
  assert.match(table, /^\| open, edit, save, quit \| 1 \| 1 \| 0 \| 0 \|$/m);
});

test("frozen starts are counted and warned about, and are no failure", () => {
  const { failures, warnings, table } = judge({ planned: 2, starts: [ready, frozen], flows: [stuck, passed] });
  assert.deepEqual(failures, []);
  assert.deepEqual(warnings, ["2 of 4 starts with the product's compositing froze"]);
  assert.match(table, /^\| start and quit, no debugger \| 2 \| 1 \| 1 \| 0 \|$/m);
});

test("when every start freezes, it says that the product setting was not checked", () => {
  const all = judge({ planned: 2, starts: [frozen, frozen], flows: [stuck] });
  assert.deepEqual(all.failures, []);
  assert.ok(all.warnings.includes("the product setting was NOT checked: no start got through"));
  const flowOnly = judge({ planned: 1, starts: [ready], flows: [stuck] });
  assert.ok(flowOnly.warnings.includes("open, edit, save and quit was NOT checked with the product setting"));
});

test("anything but a freeze is a failure, also beside frozen starts", () => {
  const wrong: Start[] = [
    { ...ready, outcome: "late" },
    { ...ready, outcome: "ended", exitCode: 7 },
    { ...ready, outcome: "core-failed" },
    { ...ready, outcome: "no-start" },
    { ...ready, outcome: null },
    { ...ready, killed: true },
    { ...ready, died: true },
  ];
  for (const start of wrong) assert.equal(judge({ planned: 2, starts: [frozen, start], flows: [passed] }).failures.length, 1, JSON.stringify(start));
  assert.deepEqual(judge({ planned: 1, starts: [ready], flows: [stuck, { outcome: "failed", step: "save" }] }).failures, ['open, edit, save and quit failed at "save"']);
  assert.equal(judge({ planned: 1, starts: [frozen], flows: [stuck], cutOff: true }).failures.length, 1, "nobody knows what the rest was doing");
  assert.equal(judge({ planned: 1, starts: [], flows: [passed] }).failures.length, 1);
  assert.equal(judge({ planned: 1, starts: [ready], flows: [] }).failures.length, 1);
});

test("the flow opens, edits, saves and quits", async () => {
  assert.deepEqual(await flowOnce("cpu"), passed);
});

test("an app that ends by itself is not taken for a frozen one; one whose main process stops is", { skip: process.platform !== "win32" }, async (t) => {
  // Made-up faults: not counted among the suite's own starts, and kept out of its log.
  const counted = process.env.KOMADIRECTOR_STARTS_FILE;
  delete process.env.KOMADIRECTOR_STARTS_FILE;
  for (const name of ["log", "warn", "error"] as const) t.mock.method(console, name, () => undefined);
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-product-check-test-"));
  try {
    const ends = path.join(dir, "ends.cjs");
    await writeFile(ends, "process.exit(7);");
    // Stops the main thread as soon as "core starting" is the log's last line, as the freeze does.
    const stops = path.join(dir, "stops.cjs");
    await writeFile(
      stops,
      `const fs = require("node:fs"), path = require("node:path");
      const logs = path.join(process.env.KOMADIRECTOR_USER_DATA_DIR, "logs");
      setInterval(() => {
        let last = "";
        try {
          for (const name of fs.readdirSync(logs)) if (name.startsWith("shell-")) last = fs.readFileSync(path.join(logs, name), "utf8").trimEnd();
        } catch {}
        if (last.endsWith(" main: core starting")) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 180_000);
      }, 5);`,
    );
    const [ended, stopped] = await Promise.all([flowOnce("cpu", { preload: ends }), flowOnce("cpu", { preload: stops })]);
    assert.deepEqual(ended, { outcome: "failed", step: "start" });
    assert.equal(stopped.outcome, "frozen");
  } finally {
    if (counted !== undefined) process.env.KOMADIRECTOR_STARTS_FILE = counted;
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});
