// gpu-loss.ts runs its apps only on the CI runner. What takes the GPU process away is tried here on a plain process.
import assert from "node:assert/strict";
import { type ChildProcess, spawn } from "node:child_process";
import { test } from "node:test";
import { until } from "../app-driver.ts";
import { table, takeGpu } from "../gpu-loss.ts";

/** A child of this process that looks like a GPU process by its command line, and writes all the time. */
function target(): { child: ChildProcess; last(): number } {
  const child = spawn(process.execPath, ["-e", "setInterval(() => console.log(1), 50)", "--", "--type=gpu-process"], { stdio: ["ignore", "pipe", "ignore"], windowsHide: true });
  let last = 0;
  child.stdout?.on("data", () => (last = Date.now()));
  return { child, last: () => last };
}

test("resume pauses the GPU process and lets it go on; hold pauses and ends it; kill ends it", { skip: process.platform !== "win32" }, async () => {
  const { child, last } = target();
  try {
    await until(async () => last(), (at) => at > 0, "the target to run");
    const paused = await takeGpu("resume", 0, ["-HoldMs", "1500"]);
    let silence = 0;
    const watch = setInterval(() => (silence = Math.max(silence, Date.now() - last())), 50);
    paused.from(process.pid);
    const resumed = await paused.result;
    assert.ok(resumed.ok, resumed.line);
    const done = Date.now();
    await until(async () => last(), (at) => at > done, "the target to go on");
    clearInterval(watch);
    paused.stop();
    assert.ok(silence >= 1_000, `silent for ${silence} ms only`);

    const held = await takeGpu("hold", 0, ["-HoldMs", "200"]);
    held.from(process.pid);
    assert.match((await held.result).line, new RegExp(`^hold: gpu-process ${child.pid}, `));
    await until(async () => child.exitCode ?? child.signalCode, (end) => end !== null, "the target to end");
    await held.ended(10_000); // its last line is there by then
    assert.match(held.seen()[0]!, new RegExp(`^gpu-process ${child.pid} ended \\d+ ms after it started, exit code 1$`));
    held.stop();
  } finally {
    child.kill();
  }
  const other = target();
  try {
    await until(async () => other.last(), (at) => at > 0, "the second target to run");
    const kill = await takeGpu("kill", 0);
    kill.from(process.pid);
    assert.ok((await kill.result).ok);
    kill.stop();
    await until(async () => other.child.exitCode ?? other.child.signalCode, (end) => end !== null, "the second target to end");
  } finally {
    other.child.kill();
  }
});

test("a GPU process that something else ends while it is paused counts as taken", { skip: process.platform !== "win32" }, async () => {
  const { child, last } = target();
  const helper = await takeGpu("hold", 0, ["-HoldMs", "4000"]);
  try {
    await until(async () => last(), (at) => at > 0, "the target to run");
    helper.from(process.pid);
    await until(async () => Date.now() - last(), (silent) => silent > 1_000, "the target to be paused");
    child.kill();
    const { ok, line } = await helper.result;
    assert.ok(ok, line);
    assert.match(line, /was ended by something else meanwhile$/);
  } finally {
    helper.stop();
    child.kill();
  }
});

test("a process that is older than the app is not touched: it only has the ID of the app as its parent", { skip: process.platform !== "win32" }, async () => {
  const { child, last } = target();
  const helper = await takeGpu("kill", 0, ["-ParentLaterMs", "60000", "-SearchMs", "1500"]);
  try {
    await until(async () => last(), (at) => at > 0, "the target to run");
    helper.from(process.pid);
    assert.deepEqual(await helper.result, { ok: false, line: "no gpu-process" });
    const done = Date.now();
    await until(async () => last(), (at) => at > done, "the target to go on");
    assert.equal(child.exitCode ?? child.signalCode, null);
  } finally {
    helper.stop();
    child.kill();
  }
});

test("a GPU process that ends by itself is told with its exit code", { skip: process.platform !== "win32" }, async () => {
  const helper = await takeGpu("kill", 60_000);
  const child = spawn(process.execPath, ["-e", "setTimeout(() => process.exit(34), 1500)", "--", "--type=gpu-process"], { stdio: "ignore", windowsHide: true });
  try {
    helper.from(process.pid);
    const { ok, line } = await helper.result;
    assert.equal(ok, false);
    assert.match(line, new RegExp(`^by itself, before its turn: gpu-process ${child.pid} ended \\d+ ms after it started, exit code 34$`));
  } finally {
    helper.stop();
    child.kill();
  }
});

test("only starts that lost their GPU process are compared; a freeze of the others has its own column", () => {
  const rows = table([
    { variant: "hold", delay: 100, outcome: "frozen", killed: false, died: false, done: true },
    { variant: "hold", delay: 250, outcome: "ready", killed: true, died: false, done: true },
    { variant: "hold", delay: 500, outcome: "ready", killed: false, died: false, done: false },
    { variant: "hold", delay: 500, outcome: "ready", killed: false, died: true, done: true },
    { variant: "hold", delay: 0, outcome: "frozen", killed: false, died: false, done: false },
  ]).split("\n");
  assert.equal(rows[2], "| hold | 3 | 1 | 100 | 1 | 1 | 1 | 0 | 2 | 1 |");
  assert.equal(rows[3], "| resume | 0 | 0 | - | 0 | 0 | 0 | 0 | 0 | 0 |");
});
