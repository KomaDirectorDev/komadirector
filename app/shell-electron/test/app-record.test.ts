// The records of a stuck app have to work on the day an app gets stuck, so they are tried on apps that are
// stopped on purpose: the main process, then the page's frames.
import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { appendFileSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { type TestContext, after, before, describe, test } from "node:test";
import { until } from "./app-driver.ts";
import { LaunchStages, StartWatch, appState, compositingOf, frozenWithoutLine, goneLine, killApp, knownChildren, mainProcess, missingFrames, noteStart, startState } from "./app-record.ts";
import { AppEnded, type Launched, launch } from "./launch.ts";
import { coreStartingAt, headline, limited, outcomeOf, startBurners, startOnce, summary } from "./start-check.ts";

const windowsOnly = { skip: process.platform !== "win32" };
const APP_STATE = path.join(import.meta.dirname, "app-state.ps1");
const POWERSHELL = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"];

/** Runs PowerShell to its end; resolves to its output. */
const powershell = (...args: string[]): Promise<string> =>
  new Promise((resolve) => execFile("powershell.exe", [...POWERSHELL, ...args], { windowsHide: true, timeout: 60_000 }, (_error, out) => resolve(out)));

const alive = (pid: number): boolean => {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
};

/** Whether `record` lacks the stacks because this machine blocks Add-Type; says so in the test's output. */
function withoutStacks(t: TestContext, record: string): boolean {
  const reason = /stacks not read: (Add-Type is blocked: .*)/.exec(record)?.[1];
  if (reason) t.diagnostic(`stacks not checked: ${reason}`);
  return reason !== undefined;
}

const SHELL = "2026-12-24T04:01:16.072+09:00 INFO    shell-main main: ";

test("a start is judged by the shell's log", () => {
  assert.equal(outcomeOf(""), "no-start");
  assert.equal(outcomeOf(`${SHELL}KomaDirector 0.1.0 starting (Electron 45.6.1)\n`), "no-start");
  assert.equal(outcomeOf(`${SHELL}core starting\n`), "frozen");
  assert.equal(outcomeOf(`${SHELL}core starting\n${SHELL}core announced project opening 1\n${SHELL}core ready\n`), "ready");
  assert.equal(outcomeOf(`${SHELL}core starting\n${SHELL.replace("INFO ", "ERROR")}core failed (start-timeout)\n`), "core-failed");
  assert.equal(outcomeOf(`${SHELL}core starting\n`, true), "ended", "gone, so not frozen");
  assert.equal(outcomeOf(`${SHELL}core starting\n${SHELL}core ready\n`, true), "ready");
});

test("a silent start is timed from \"core starting\", not from its launch", () => {
  assert.equal(coreStartingAt(`${SHELL}KomaDirector 0.1.0 starting (Electron 45.6.1)\n`), null);
  assert.equal(coreStartingAt(`2026-12-24T04:00:01.000+09:00 INFO    shell-main main: KomaDirector 0.1.0 starting\n${SHELL}core starting\n`), Date.parse("2026-12-24T04:01:16.072+09:00"));
  assert.equal(headline({ mode: "coverage", outcome: "frozen", sinceCoreStarting: 29_840 }, "frozen"), 'coverage: frozen, 29.8 s after "core starting"');
  assert.equal(headline({ mode: "plain", outcome: "ended", exitCode: 7, sinceCoreStarting: null }, "ended"), 'plain: ended (exit code 7), before "core starting"');
});

test("the start check counts each mode by itself", () => {
  const table = summary([
    { mode: "plain", outcome: "ready", ms: 2_000, killed: false },
    { mode: "plain", outcome: "ready", ms: 2_000, killed: false, died: true, exitCode: 9 },
    { mode: "plain", outcome: "frozen", ms: 40_000, killed: false },
    { mode: "plain", outcome: "late", ms: 40_000, killed: false },
    { mode: "plain", outcome: "ended", ms: 1_000, killed: false, exitCode: 7 },
    { mode: "debugger", outcome: "ready", ms: 3_000, killed: true },
  ]).split("\n");
  assert.equal(table[2], "| plain | 5 | 2 | 1 | 1 | 1 (exit code 7) | 0 | 0 | 0 | 1 (exit code 9) | 2.0 | 2.0 |");
  assert.equal(table[3], "| debugger | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 1 | 0 | 3.0 | 3.0 |");
  assert.equal(table[4], "| coverage | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | - |");
  assert.match(table[5]!, /^\| nogpu \| 0 /);
  assert.match(table[6]!, /^\| nocompositing \| 0 /);
});

// Only whether the message reaches the app: an app that starts slowly, freezes or takes long to quit is what the
// start check counts, not a failure here. One start takes up to about 165 s with its record and its kill; the second
// follows only a quick first one, so both fit into the 6 min an attempt of the suite has (ci.yml).
// These starts always have the product's compositing. A freeze does not fail the test, so it is told in the run.
test("a plain start begins to quit when it is asked to, without a debugger", { timeout: 300_000 }, async (t) => {
  const began = Date.now();
  const starts = [await startOnce("plain")];
  if (!starts[0]!.quitting && Date.now() - began < 90_000) starts.push(await startOnce("plain"));
  for (const s of starts) {
    noteStart("start", "product");
    if (s.outcome === "frozen") noteStart("frozen", "product");
  }
  const frozen = starts.filter((s) => s.outcome === "frozen").length;
  if (frozen) {
    const text = `${frozen} of ${starts.length} plain starts (product settings, no debugger) froze after "core starting"`;
    console.log(`::warning::${text}`);
    try {
      if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${text}. The test result does not depend on it.\n\n`);
    } catch (error) {
      console.log(`not written to the step summary: ${String(error)}`);
    }
  }
  if (starts.some((s) => s.quitting)) return;
  const deaf = starts.filter((s) => s.outcome === "ready" && s.killed);
  assert.ok(deaf.length < 2, "two apps in a row were ready and did not begin to quit when asked");
  t.skip(`not checked, no start got that far: ${starts.map((s) => `${s.outcome}${s.killed ? ", killed" : s.died ? ", ended by itself" : ""}`).join("; ")}`);
});

test("a start that never ends is given up", async () => {
  let gaveUp = 0;
  const giveUp = async (): Promise<void> => void (gaveUp += 1);
  await limited(new Promise(() => undefined), 50, giveUp);
  assert.equal(gaveUp, 1);
  await limited(Promise.resolve(), 60_000, giveUp);
  assert.equal(gaveUp, 1);
});

test("the busy processes use the CPU while the check runs", windowsOnly, async () => {
  const burners = startBurners(2);
  try {
    assert.equal(burners.pids.length, 2);
    const cpu = async (): Promise<number[]> => (await powershell("-Command", `Get-Process -Id ${burners.pids.join(",")} | ForEach-Object { [int]$_.TotalProcessorTime.TotalMilliseconds }`)).trim().split(/\s+/).map(Number);
    const first = await cpu();
    // Each uses about a second of CPU per second; a second in 30 is enough on a machine that is busy already.
    await until(cpu, (now) => now.length === 2 && now.every((ms, i) => ms > first[i]! + 1_000), "both to use the CPU", 30_000);
    assert.equal(burners.alive(), 2);
  } finally {
    burners.stop();
  }
  await until(async () => burners.alive(), (n) => n === 0, "the busy processes to stop");
});

test("no busy process outlives a check that is killed", async () => {
  const code = `import { startBurners } from ${JSON.stringify(pathToFileURL(path.join(import.meta.dirname, "start-check.ts")).href)};
    console.log(startBurners(2).pids.join(" "));`;
  const parent = spawn(process.execPath, ["--input-type=module-typescript", "-e", code], { stdio: ["ignore", "pipe", "inherit"], windowsHide: true });
  const pids = await new Promise<number[]>((resolve) => parent.stdout.once("data", (line: Buffer) => resolve(line.toString().trim().split(" ").map(Number))));
  assert.equal(pids.length, 2);
  await new Promise((resolve) => setTimeout(resolve, 1_000)); // they are past their own start
  assert.ok(pids.every(alive));
  parent.kill("SIGKILL");
  await until(async () => pids.filter(alive), (left) => left.length === 0, "the busy processes to end");
});

describe("reading a process that goes on", windowsOnly, () => {
  let folder: string;
  let ticks = 0;
  const target = spawn(process.execPath, ["-e", "setInterval(() => console.log(1), 50)"], { stdio: ["ignore", "pipe", "ignore"], windowsHide: true });
  target.stdout.on("data", () => (ticks = Date.now()));

  before(async () => {
    folder = await mkdtemp(path.join(tmpdir(), "komadirector-record-target-"));
    await mkdir(path.join(folder, "logs"));
  });
  after(async () => {
    target.kill();
    if (folder) await rm(folder, { recursive: true, force: true, maxRetries: 5 });
  });

  test("a reader that is killed while it holds a thread does not leave it paused", async (t) => {
    const held = execFile("powershell.exe", [...POWERSHELL, "-File", APP_STATE, "-ProcessId", String(target.pid), "-HoldMs", "60000"], { windowsHide: true });
    let output = "";
    held.stdout?.on("data", (text: string) => (output += text));
    try {
      await until(async () => output.includes("Add-Type is blocked") || Date.now() - ticks > 2_000, Boolean, "the target to be paused", 60_000);
      if (withoutStacks(t, output)) return;
    } finally {
      held.kill("SIGKILL");
    }
    const killed = Date.now();
    await until(async () => ticks, (last) => last > killed, "the target to go on");
  });

  test("without Add-Type only the stacks are missing", async () => {
    await writeFile(path.join(folder, "logs", "core-20260101-000000-1.log"), "the core's last line\n");
    const record = await powershell("-Command", `$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; & '${APP_STATE}' -ProcessId ${target.pid} -Logs '${path.join(folder, "logs")}'`);
    assert.match(record, /cpu .* node\.exe main/);
    assert.match(record, /stacks not read: Add-Type is blocked: /);
    assert.match(record, /the core's last line/);
  });

  test("an ID from an earlier launch is neither read nor killed", async () => {
    await writeFile(path.join(folder, "logs", `shell-20260101-000000-${target.pid}.log`), "an earlier launch\n");
    assert.equal(await mainProcess(folder, Date.now()), null, "that log is older than the launch");
    const old = new Date(2026, 0, 1).getTime();
    assert.deepEqual(await mainProcess(folder, old), { pid: target.pid, startedBy: "20260101-000000" });
    const record = await appState(folder, old, 60_000);
    assert.match(record, /its ID belongs to another process now/);
    assert.match(record, /an earlier launch/);
    assert.match(await killApp(folder, old), /is left alone/);
    assert.ok(alive(target.pid!));
  });
});

test("a start is counted as frozen only when nothing follows \"core starting\" for 31 s", () => {
  const at = Date.parse("2026-12-24T04:01:16.072+09:00");
  assert.equal(startState("", at), "waiting");
  assert.equal(startState(`${SHELL}KomaDirector 0.1.0 starting (Electron 45.6.1)\n`, at + 60_000), "waiting", "the core was not started yet");
  assert.equal(startState(`${SHELL}core starting\n`, at + 30_000), "waiting");
  assert.equal(startState(`${SHELL}core starting\n`, at + 31_000), "frozen");
  assert.equal(startState(`${SHELL}core starting\n${SHELL}core ready\n`, at + 60_000), "past");
  assert.equal(startState(`${SHELL}core starting\n${SHELL.replace("INFO ", "ERROR")}core failed (start-timeout)\n`, at + 60_000), "past");
});

test("a freeze without the line \"core starting\" needs a core that is ready and a shell that still runs", async (t) => {
  t.mock.method(console, "warn", () => undefined); // a made-up freeze, kept out of the log
  const counted = process.env.KOMADIRECTOR_STARTS_FILE;
  delete process.env.KOMADIRECTOR_STARTS_FILE;
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-lost-line-"));
  const gone = spawn(process.execPath, ["-e", ""], { stdio: "ignore", windowsHide: true });
  await new Promise((resolve) => gone.once("exit", resolve));
  const since = new Date(2026, 0, 1).getTime();
  /** Whether the flow's start watch calls the app with the main process `pid` frozen. */
  const watched = async (pid: number, line = `${SHELL}KomaDirector 0.1.0 starting (Electron 45.6.1)\n`): Promise<boolean> => {
    let told = false;
    const log = path.join(dir, "logs", `shell-20260102-000000-${pid}.log`);
    await writeFile(log, line);
    const watch = new StartWatch(dir, since, "product", () => (told = true));
    await watch.look();
    watch.stop();
    await rm(log);
    return told;
  };
  try {
    assert.equal(await frozenWithoutLine(dir, process.pid), false, "no logs folder");
    await mkdir(path.join(dir, "logs"));
    const core = path.join(dir, "logs", "core-20260102-000001-2.log");
    const line = "2026-01-02T00:00:01.000+09:00 INFO    core komadirector: core";
    await writeFile(core, `${line} 0.1.0 starting (pid 2)\n`);
    assert.equal(await frozenWithoutLine(dir, process.pid), false, "the core is not ready");
    assert.equal(await watched(process.pid), false, "the core is not ready");
    await writeFile(core, `${line} 0.1.0 starting (pid 2)\n${line} ready on port 51234\n`);
    assert.equal(await frozenWithoutLine(dir, process.pid), true);
    assert.equal(await watched(process.pid), true);
    assert.equal(await watched(process.pid, ""), true, "an empty shell log");
    assert.equal(await frozenWithoutLine(dir, gone.pid!), false, "the shell has ended");
    assert.equal(await watched(gone.pid!), false, "the shell has ended");
    // The suites' own count does not change: only a caller that asks for it hears of such a start.
    await writeFile(path.join(dir, "logs", `shell-20260102-000000-${process.pid}.log`), "");
    process.env.KOMADIRECTOR_STARTS_FILE = path.join(dir, "starts.log");
    const plain = new StartWatch(dir, since, "cpu");
    await plain.look();
    plain.stop();
    assert.equal(await readFile(path.join(dir, "starts.log"), "utf8"), "start cpu\n");
  } finally {
    if (counted === undefined) delete process.env.KOMADIRECTOR_STARTS_FILE;
    else process.env.KOMADIRECTOR_STARTS_FILE = counted;
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("starts and freezes are counted in the file that the suite's retry script names", async (t) => {
  // Kept out of the log: a search for frozen starts would count this made-up one.
  const warn = t.mock.method(console, "warn", () => undefined);
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-starts-"));
  const before = process.env.KOMADIRECTOR_STARTS_FILE;
  try {
    process.env.KOMADIRECTOR_STARTS_FILE = path.join(dir, "starts.log");
    await mkdir(path.join(dir, "logs"));
    const log = path.join(dir, "logs", "shell-20260102-000000-1.log");
    let told = 0;
    const watch = new StartWatch(dir, new Date(2026, 0, 1).getTime(), "cpu", () => (told += 1));
    await writeFile(log, `${SHELL}core starting\n`.replace("2026-12-24", "2026-01-02"));
    await watch.look();
    await watch.look();
    assert.equal(await readFile(path.join(dir, "starts.log"), "utf8"), "start cpu\nfrozen cpu\n", "a freeze is counted once");
    assert.equal(warn.mock.callCount(), 1);
    assert.equal(told, 1);
    assert.match(String(warn.mock.calls[0]!.arguments[0]), /frozen at its start/);
    watch.noWindow(true);
    const other = new StartWatch(dir, new Date(2026, 0, 1).getTime(), "product");
    other.noWindow(true); // no shell log was read yet
    await writeFile(log, `${SHELL}core starting\n${SHELL}core ready\n`.replaceAll("2026-12-24", "2026-01-02"));
    await other.look();
    other.noWindow(true);
    other.noWindow(false); // the main process did not answer
    const counted = await readFile(path.join(dir, "starts.log"), "utf8");
    assert.equal(counted, "start cpu\nfrozen cpu\nstart product\nunknown product\nno-window product\nunknown product\n", "a frozen start is not counted as one without a window too");
  } finally {
    if (before === undefined) delete process.env.KOMADIRECTOR_STARTS_FILE;
    else process.env.KOMADIRECTOR_STARTS_FILE = before;
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("tests put the windows together on the CPU unless the run says otherwise", () => {
  assert.equal(compositingOf(""), "cpu");
  assert.equal(compositingOf("product"), "product");
  assert.throws(() => compositingOf("gpu"), /must be cpu or product/);
});

test("a lost child is noted among the stages; the children the app knows are named by type and age", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-record-"));
  try {
    const stages = new LaunchStages(dir);
    assert.deepEqual(stages.lostChildren(), []);
    const line = goneLine({ type: "Utility", serviceName: "network.mojom.NetworkService", reason: "crashed", exitCode: -1073741819 }, Date.UTC(2026, 11, 24));
    assert.equal(line, "2026-12-24T00:00:00.000Z child process gone: Utility network.mojom.NetworkService, reason crashed, exit code -1073741819");
    appendFileSync(stages.file, `${line}\n`); // as the app does
    stages.reached("first window");
    assert.deepEqual(stages.lostChildren(), [line]);
    assert.match(stages.toString(), /launch called\n.* child process gone: .*\n.* first window$/);
  } finally {
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
  const children = [{ type: "Browser", pid: 1, creationTime: 1_000 }, { type: "Utility", serviceName: "network.mojom.NetworkService", pid: 2, creationTime: 3_500 }];
  assert.equal(knownChildren(children, 5_000), "children the app knows: Browser 1 (4.0 s old), Utility network.mojom.NetworkService 2 (1.5 s old)");
  assert.match(knownChildren(null, 5_000), /did not answer$/);
});

test("an app without a log is not an error, and stages outlive their folder", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-record-"));
  assert.match(await appState(dir, 0), /^\(app state: /);
  const stages = new LaunchStages(dir);
  await rm(dir, { recursive: true });
  stages.reached("first window");
  assert.match(stages.toString(), /\+\d+ ms launch called\n.* first window$/);
});

describe("records of a stuck app", () => {
  let shell: Launched;
  let userData: string;
  let since: number;

  before(async () => {
    since = Date.now();
    userData = await mkdtemp(path.join(tmpdir(), "komadirector-record-profile-"));
    shell = await launch({}, { userData });
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
  });
  after(async () => {
    await shell?.close();
    if (userData) await rm(userData, { recursive: true, force: true, maxRetries: 5 });
  });

  test("a page that draws has nothing to report; one that does not is named with its visibility", async () => {
    assert.equal(await missingFrames(shell.page), null);
    await shell.page.evaluate(() => {
      const w = window as unknown as { __raf?: typeof requestAnimationFrame };
      w.__raf = window.requestAnimationFrame;
      window.requestAnimationFrame = () => 0;
    });
    assert.equal(await missingFrames(shell.page), "the page drew 0 frames in 1 s (visibilityState visible)");
    await shell.page.evaluate(() => {
      window.requestAnimationFrame = (window as unknown as { __raf: typeof requestAnimationFrame }).__raf;
    });
  });

  test("a main process that waits for ever: its stack, its children and the logs, and no token", windowsOnly, async (t) => {
    const token = await shell.page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: { token: string } } }> } };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint.token;
    });
    assert.ok(token);
    // Waits until the file appears, so for as long as the record takes; at most 2 min.
    const recorded = path.join(userData, "recorded");
    const frozen = shell.app.evaluate((_electron, file) => {
      const { existsSync } = process.getBuiltinModule("node:fs");
      const never = new Int32Array(new SharedArrayBuffer(4));
      for (let i = 0; i < 120 && !existsSync(file); i += 1) Atomics.wait(never, 0, 0, 1_000);
    }, recorded);
    const state = await appState(userData, since, 60_000).finally(() => writeFile(recorded, ""));
    await frozen;
    if (!withoutStacks(t, state)) {
      assert.match(state, /main thread \d+ CrBrowserMain\n {4}ntdll!\S*Wait/);
      assert.match(state, /electron!v8::/);
    }
    for (const child of ["main", "gpu-process", "renderer", "core serve"]) assert.match(state, new RegExp(`cpu .* ${child}$`, "m"));
    assert.match(state, /^--- shell-.*\.log$[^]* main: core ready$[^]*^--- core-.*\.log$/m);
    assert.ok(!state.includes(token));
  });

  test("a record that takes too long is given up", windowsOnly, async () => {
    const began = Date.now();
    assert.match(await appState(userData, since, 50), /stopped after 50 ms/);
    assert.ok(Date.now() - began < 5_000);
  });

  // The last one here: the app starts a new network process, but nothing else should depend on that.
  test("a network process that ends is noted with its reason and exit code", async () => {
    await shell.app.evaluate(({ app }) => {
      const network = app.getAppMetrics().find((child) => child.serviceName === "network.mojom.NetworkService");
      if (!network) throw new Error("this app has no network process");
      process.kill(network.pid);
    });
    // The app can lose another child first, such as its GPU process.
    const network = (lines: string[]): string | undefined => lines.find((line) => line.includes("NetworkService"));
    const lost = await until(async () => shell.lostChildren(), (lines) => network(lines) !== undefined, "the lost network process to be noted", 10_000);
    assert.match(network(lost)!, /child process gone: Utility network\.mojom\.NetworkService, reason [\w-]+, exit code -?\d+$/);
  });
});

test("an app that ends by itself while it starts is told from one that is stuck", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-record-ended-"));
  try {
    const preload = path.join(dir, "end.cjs");
    for (const code of ["process.exit(7);", 'require("electron").app.whenReady().then(() => process.exit(7));']) {
      await writeFile(preload, code);
      const began = Date.now();
      let told: { at: number; exitCode: number | null } | null = null;
      const launched = launch({}, { preload, ended: (at, exitCode) => (told = { at, exitCode }) });
      const error = await launched.then(() => null, (e: unknown) => e);
      assert.ok(error instanceof AppEnded, `${code} ${String(error)}`);
      assert.equal(error.exitCode, 7);
      assert.ok(error.at >= began && error.at <= Date.now());
      // Without the debugger's connection there is no process to watch, only launch()'s error.
      if (code.includes("whenReady")) assert.deepEqual(told, { at: error.at, exitCode: 7 });
    }
  } finally {
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});
