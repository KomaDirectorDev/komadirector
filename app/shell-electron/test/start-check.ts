// Starts and quits the built app again and again, to find out whether its main process also freezes right after
// "core starting" without a debugger attached, as a user runs it. Not a test: `ci.yml` runs it only by
// hand ("start check"), on the runner, whose session has no screen. It refuses to run anywhere else.
//
//   node test/start-check.ts [--minutes 12] [--parallel 6] [--load 8] [--modes plain,nogpu,nocompositing,debugger,coverage]
//
// The modes take turns, so each meets the same load:
//   plain     electron.exe alone: no --inspect, no Playwright
//   nogpu     plain with Chromium's --disable-gpu: nothing is drawn with the GPU, so the main process has no call to
//             wait for in the GPU process (the suspected cause). Only this check passes the switch, never the product
//   nocompositing  plain with --disable-gpu-compositing: only the windows are put together without the GPU. By Chromium's
//             source that is enough to avoid those calls, and the rest may still use the GPU. launch() passes
//             it too, and so does the packaged app's smoke test in ci.yml only;
//             the product never does
//   debugger  started by Playwright through launch.ts, as every Electron test does
//             but with the product's compositing, which those tests do not have
//   coverage  the same with NODE_V8_COVERAGE set, which the apps of `npm run test:electron:coverage` inherit
// A start counts as good once the shell logs "core ready". Each start has its own profile and settings folder. The app
// is asked to quit first (fixtures/quit-on-message.ts, or Playwright) and killed only if it does not. A frozen one is recorded (app-record.ts) before that. No start
// takes longer than START_LIMIT_MS, and the table is kept up to date, so a check that is cut off still has results.
import { type ChildProcess, execFile, spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
import { mkdir, mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { createInterface } from "node:readline";
import { tmpdir } from "node:os";
import path from "node:path";
import { parseArgs } from "node:util";
import { bundleForElectron, guardDialogs } from "../../test/native-dialogs.ts";
import { quitProgress } from "./app-quit.ts";
import { appState, frozenWithoutLine, killApp, mainProcess } from "./app-record.ts";
import { AppEnded, WindowNotReady, launch } from "./launch.ts";

const root = path.resolve(import.meta.dirname, "..");
/**
 * From "core starting" on. The core has 30 s to start (core.ts) and the shell logs when it did not: silence after this
 * long is the shell's. The Playwright modes can stop earlier: `launch()` waits 30 s for the window.
 */
const READY_LIMIT_MS = 40_000;
/** From the launch to "core starting"; a slow start is not a freeze. */
const CORE_STARTING_LIMIT_MS = 40_000;
/** How long `launch()` may take to return once the core is ready. */
const WINDOW_LIMIT_MS = 30_000;
const QUIT_LIMIT_MS = 20_000;
/** How much longer a silent plain start is watched after its record, to tell a slow one from a frozen one. */
const LATE_LIMIT_MS = 20_000;
/**
 * For one whole start, its quit included. 12 min of starts, this, one record and one kill (20 s each) fit into the
 * step's 15 min (ci.yml).
 */
const START_LIMIT_MS = 120_000;

const MODES = ["plain", "debugger", "coverage", "nogpu", "nocompositing"] as const;
export type Mode = (typeof MODES)[number];
/** Chromium's switches for the plain starts that differ from the product. */
const SWITCHES: Partial<Record<Mode, string[]>> = { nogpu: ["--disable-gpu"], nocompositing: ["--disable-gpu-compositing"] };

/**
 * How one start went. `frozen`: the shell began to start the core and then logged nothing more, not even that the core
 * was late, while its process still ran. `ended`: the app went away by itself before "core ready", a crash for example.
 * `late`: it was counted as frozen, but went on while it was recorded or soon after (plain starts only; the others are
 * ended by `launch()`). `core-failed`: it logged a failure. `no-start`: it did not get as far as starting the core.
 */
export type Outcome = "ready" | "frozen" | "late" | "ended" | "core-failed" | "no-start";

/** Reads the outcome from the shell's log so far. `ended`: the app's process is gone and nothing here ended it. */
export function outcomeOf(shellLog: string, ended = false): Outcome {
  if (/ main: core ready$/m.test(shellLog)) return "ready";
  if (/ main: core failed/m.test(shellLog)) return "core-failed";
  if (ended) return "ended";
  return / main: core starting$/m.test(shellLog) ? "frozen" : "no-start";
}

/** When the shell began to start the core, by its log; null when it has not. */
export function coreStartingAt(shellLog: string): number | null {
  const line = /^(\S+) .* main: core starting$/m.exec(shellLog);
  return line ? Date.parse(line[1]!) : null;
}

/** One start; filled in while it runs, so one that is given up still says how far it came. */
export interface Start {
  mode: Mode;
  /** Null until it is settled. */
  outcome: Outcome | null;
  /** From the start of the process (or of `launch()`) to "core ready". */
  ms: number;
  /** The app had to be killed although it had started well: it did not quit, or froze later. */
  killed: boolean;
  /** Ready, but then the app ended without having been told to, or without a quit in its log: a crash for example. */
  died?: boolean;
  /** Asked to quit, and its log says that it began to; it may still not have finished in time (plain starts only). */
  quitting?: boolean;
  /** Of an app that ended by itself; null when it is not known. */
  exitCode?: number | null;
  /** From "core starting" until the outcome was settled; null when the shell did not get that far. */
  sinceCoreStarting?: number | null;
}

/** How an app that is gone went away: `byItself` unless `launch()` killed it. */
interface End {
  at: number;
  byItself: boolean;
  exitCode: number | null;
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

async function shellLog(userData: string): Promise<string> {
  try {
    const dir = path.join(userData, "logs");
    const name = (await readdir(dir)).filter((n) => n.startsWith("shell-")).sort().at(-1);
    return name ? (await readFile(path.join(dir, name), "utf8")).replaceAll("\r", "") : "";
  } catch {
    return ""; // not written yet
  }
}

/** Waits until the log settles the outcome of `start`, the time is up or `end` says that nothing more will come. */
async function settle(start: Start, userData: string, began: number, end: () => End | null): Promise<Outcome> {
  for (;;) {
    const gone = end(); // read before the log, so its last lines still count
    const log = await shellLog(userData);
    const outcome = outcomeOf(log, gone?.byItself);
    const starting = coreStartingAt(log);
    const late = Date.now() > (starting === null ? began + CORE_STARTING_LIMIT_MS : starting + READY_LIMIT_MS);
    if (gone || late || outcome === "ready" || outcome === "core-failed") {
      if (outcome === "ended") start.exitCode = gone?.exitCode ?? null;
      const at = gone?.at ?? Date.now();
      start.ms = at - began;
      start.sinceCoreStarting = starting === null ? null : at - starting;
      return (start.outcome = outcome);
    }
    await sleep(100);
  }
}

/** Without `force` it asks the app's windows to close. Resolves to what taskkill said. */
function taskkill(pid: number, force: boolean): Promise<string> {
  return new Promise((resolve) => execFile("taskkill.exe", [...(force ? ["/T", "/F"] : []), "/PID", String(pid)], { windowsHide: true }, (error, out, err) => resolve(`${error ? `exit code ${error.code}` : "exit code 0"}, ${`${out} ${err}`.replace(/\s+/g, " ").trim()}`)));
}

/** Names a start that went wrong: its mode, exit code and how long it was silent. */
export function headline(start: Pick<Start, "mode" | "outcome" | "exitCode" | "sinceCoreStarting">, what: string): string {
  const code = start.outcome === "ended" ? ` (exit code ${start.exitCode ?? "unknown"})` : "";
  const ms = start.sinceCoreStarting;
  return `${start.mode}: ${what}${code}, ${ms === null || ms === undefined ? 'before "core starting"' : `${(ms / 1000).toFixed(1)} s after "core starting"`}`;
}

/** Prints what a start that went wrong was doing. */
async function report(start: Start, what: string, userData: string, since: number): Promise<void> {
  console.log(`::group::${headline(start, what)}\n${await appState(userData, since)}\n::endgroup::`);
}

/** What `startPlain` does differently: more switches, and a hook that gets the app's process ID once it runs. */
export interface PlainOptions {
  args?: string[];
  spawned?: (pid: number) => void;
  /** Whether this start, now ready, is first closed with taskkill, to log what comes of it. */
  tryClose?: () => boolean;
  /** How much longer the process may take to go away once its quit is over: Windows can be slow (app-quit.ts). Default 0. */
  goneMs?: number;
  /** Counts a `no-start` that `frozenWithoutLine` finds (app-record.ts) as `frozen`, watched as long as one. */
  lostLine?: boolean;
}

let quitter: Promise<string> | undefined;

async function startPlain(start: Start, config: string, userData: string, options: PlainOptions): Promise<void> {
  const dialogs = await guardDialogs("start-check");
  const preload = await (quitter ??= bundleForElectron(path.join(import.meta.dirname, "fixtures", "quit-on-message.ts")));
  const began = Date.now();
  const child: ChildProcess = spawn(createRequire(import.meta.url)("electron") as unknown as string, [...(process.platform === "linux" ? ["--no-sandbox"] : []), ...dialogs.args, "-r", preload, ...(options.args ?? []), root], {
    env: { ...process.env, ...dialogs.env, KOMADIRECTOR_TEST: "1", KOMADIRECTOR_CONFIG_DIR: config, KOMADIRECTOR_USER_DATA_DIR: userData },
    stdio: ["ignore", "pipe", "pipe", "ipc"],
    windowsHide: true,
  });
  if (child.pid !== undefined) options.spawned?.(child.pid);
  let end: End | null = null;
  const ended = (): End | null => end; // read anew each time
  const exited = new Promise<void>((resolve) => {
    const gone = (exitCode: number | null): void => {
      end = { at: Date.now(), byItself: true, exitCode };
      resolve();
    };
    child.once("exit", gone);
    child.once("error", (error) => {
      console.log(`${start.mode}: ${String(error)}`);
      gone(null);
    });
  });
  child.stdout?.resume();
  // Chromium's own lines about its GPU process: they say when it ended and with which code.
  if (child.stderr) {
    createInterface({ input: child.stderr }).on("line", (line) => {
      if (line.includes("gpu_process_host")) console.log(`${start.mode}: app ${child.pid}: ${line}`);
    });
  }
  dialogs.watch(child);

  const outcome = await settle(start, userData, began, () => end);
  if (outcome !== "ready") await report(start, outcome, userData, began);
  const lost = outcome === "no-start" && options.lostLine === true && child.pid !== undefined && (await frozenWithoutLine(userData, child.pid));
  if (lost) {
    start.outcome = "frozen";
    console.log(`${start.mode}: app ${child.pid}: its core is ready and its process runs, so only the line "core starting" is missing: frozen`);
  }
  if (outcome === "frozen" || lost) {
    const until = Date.now() + LATE_LIMIT_MS;
    while (!end && Date.now() < until && outcomeOf(await shellLog(userData)) === outcome) await sleep(250);
    const gone = ended(); // read before the log, so its last lines still count
    const log = await shellLog(userData);
    const now = outcomeOf(log, gone !== null);
    if (now === "ready" || now === "core-failed" || (lost && now === "frozen")) {
      start.outcome = "late";
      console.log(headline(start, "it went on after all: slow, not frozen"));
    } else if (gone && now === "ended") {
      const starting = coreStartingAt(log);
      Object.assign(start, { outcome: now, exitCode: gone.exitCode, ms: gone.at - began, sinceCoreStarting: starting === null ? null : gone.at - starting });
      console.log(headline(start, "ended by itself after all, not frozen"));
    }
  }
  if (outcome === "ready" && !end && child.pid !== undefined && options.tryClose?.()) {
    // In run 51448444430 no app closed this way began to quit. Its answer was not kept then.
    const said = await taskkill(child.pid, false);
    await Promise.race([exited, sleep(QUIT_LIMIT_MS / 2)]);
    const quitting = (await shellLog(userData)).includes(" main: quitting: ");
    console.log(`${start.mode}: taskkill without /F: ${said}; the app ${end ? "ended" : quitting ? "began to quit" : "did not begin to quit"}`);
  }
  // The core refuses a quit while the project is still opening, so a refused one is asked again.
  for (let attempt = 0; attempt < 2 && outcome === "ready" && !end; attempt += 1) {
    if (child.connected) child.send("quit", () => undefined); // it may end meanwhile
    await Promise.race([exited, sleep(QUIT_LIMIT_MS / 2)]);
  }
  if (options.goneMs && outcome === "ready" && !end && quitProgress(await shellLog(userData), 0) === "over") {
    const over = Date.now();
    await Promise.race([exited, sleep(options.goneMs)]);
    console.log(`${start.mode}: the app's quit was over, but its process ${end ? "took": "was still there after"} ${((Date.now() - over) / 1000).toFixed(1)} s more`);
  }
  const gone = ended();
  if (outcome === "ready") start.quitting = (await shellLog(userData)).includes(" main: quitting: ");
  if (gone && outcome === "ready" && !start.quitting) {
    start.died = true;
    start.exitCode = gone.exitCode;
    await report(start, `ready, then ended by itself (exit code ${gone.exitCode ?? "unknown"})`, userData, began);
  }
  start.killed = !gone && outcome === "ready";
  if (start.killed) await report(start, "ready, but it did not quit", userData, began);
  if (!end && child.pid !== undefined) await taskkill(child.pid, true);
  await Promise.race([exited, sleep(5_000)]);
}

async function startWithPlaywright(start: Start, userData: string, coverage: string | null): Promise<void> {
  const began = Date.now();
  let end: End | null = null;
  const ended = (): End | null => end; // read anew each time
  // As users run it: the tests' own setting avoids the freeze that is counted here.
  const launched = launch(coverage === null ? {} : { NODE_V8_COVERAGE: coverage }, { userData, compositing: "product", ended: (at, exitCode) => (end = { at, byItself: true, exitCode }) });
  // It has recorded the app by then, and killed it if it still ran.
  launched.catch((error: unknown) => {
    if (error instanceof AppEnded) end = { at: error.at, byItself: true, exitCode: error.exitCode };
    else end ??= { at: error instanceof WindowNotReady ? error.at : Date.now(), byItself: false, exitCode: null };
  });
  const outcome = await settle(start, userData, began, () => end);
  if (outcome === "ended" || (outcome !== "ready" && !end)) await report(start, outcome, userData, began);
  else if (outcome !== "ready") {
    // launch() gave up first and has printed its record above, which names neither the mode nor this time.
    const main = await mainProcess(userData, began);
    console.log(headline(start, `${outcome}, launch() gave up on app ${main?.pid ?? "(no log)"} and recorded it`));
  }
  const stuck = outcome === "frozen" || outcome === "no-start";
  // A launch that never returns gives no handle to close: the app is ended by its process ID.
  const shell = await Promise.race([launched.catch(() => null), sleep(stuck ? 0 : WINDOW_LIMIT_MS).then(() => null)]);
  if (shell && !stuck) {
    await shell.close().catch((error: unknown) => {
      start.killed = outcome === "ready";
      console.log(`${start.mode}: ${String(error)}`);
    });
    return;
  }
  const gone = ended();
  if (outcome === "ready" && gone?.byItself) {
    start.died = true;
    start.exitCode = gone.exitCode;
    console.log(headline(start, `ready, then ended by itself (exit code ${gone.exitCode ?? "unknown"})`));
  } else if (outcome === "ready") {
    start.killed = true;
    await report(start, "ready, but launch() did not return a window", userData, began);
  }
  if (!end) console.log(`${start.mode}: ${await killApp(userData, began)}`); // it can not be asked to quit any more
  await Promise.race([launched.then((l) => l.close()).catch(() => undefined), sleep(5_000)]);
}

/** Runs `work`, but calls `giveUp` and goes on when it takes longer than `ms`. */
export async function limited(work: Promise<void>, ms: number, giveUp: () => Promise<void>): Promise<void> {
  let timer: NodeJS.Timeout | undefined;
  const late = new Promise<"late">((resolve) => (timer = setTimeout(() => resolve("late"), ms)));
  try {
    if ((await Promise.race([work, late])) === "late") await giveUp();
  } finally {
    clearTimeout(timer);
    work.catch(() => undefined); // given up: nobody waits for it any more
  }
}

export async function startOnce(mode: Mode, options: PlainOptions = {}): Promise<Start> {
  const dir = await mkdtemp(path.join(tmpdir(), "komadirector-start-check-"));
  const [config, userData, coverage] = ["config", "profile", "coverage"].map((name) => path.join(dir, name)) as [string, string, string];
  await Promise.all([mkdir(config), mkdir(userData)]);
  const start: Start = { mode, outcome: null, ms: 0, killed: false };
  const began = Date.now();
  try {
    const args = SWITCHES[mode];
    const work = mode === "debugger" || mode === "coverage" ? startWithPlaywright(start, userData, mode === "coverage" ? coverage : null) : startPlain(start, config, userData, args ? { ...options, args } : options);
    await limited(work, START_LIMIT_MS, async () => {
      if (start.outcome === null) {
        start.outcome = outcomeOf(await shellLog(userData));
        start.ms = Date.now() - began;
      }
      if (start.outcome === "ready" && !start.died) start.killed = true;
      await report(start, `${start.outcome}, given up after ${START_LIMIT_MS / 1000} s`, userData, began);
      console.log(`${mode}: ${await killApp(userData, began)}`);
    });
    return { ...start }; // a start that was given up may still write to its own
  } finally {
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => undefined);
  }
}

/** The results as a Markdown table, one row per mode. */
export function summary(starts: readonly Start[]): string {
  const rows = MODES.map((mode) => {
    const own = starts.filter((s) => s.mode === mode);
    const count = (outcome: Outcome): number => own.filter((s) => s.outcome === outcome).length;
    const codes = (gone: Start[]): string => (gone.length ? ` (exit code ${[...new Set(gone.map((s) => s.exitCode ?? "unknown"))].join(", ")})` : "");
    const died = own.filter((s) => s.died);
    const times = own.filter((s) => s.outcome === "ready").map((s) => s.ms).sort((a, b) => a - b);
    const at = (part: number): string => (times.length ? (times[Math.min(times.length - 1, Math.floor(times.length * part))]! / 1000).toFixed(1) : "-");
    return `| ${mode} | ${own.length} | ${count("ready")} | ${count("frozen")} | ${count("late")} | ${count("ended")}${codes(own.filter((s) => s.outcome === "ended"))} | ${count("core-failed")} | ${count("no-start")} | ${own.filter((s) => s.killed).length} | ${died.length}${codes(died)} | ${at(0.5)} | ${at(1)} |`;
  });
  return ["| mode | starts | ready | frozen | late | ended by itself | core failed | no start | killed after ready | ended by itself after ready | median s | longest s |", "|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|", ...rows].join("\n");
}

/**
 * Starts `load` processes that each keep one CPU busy, like the workers of `local core`'s pytest, until `stop()` or the
 * end of this process, however it ends. `alive()`: how many still run.
 */
export function startBurners(load: number): { pids: number[]; alive(): number; stop(): void } {
  const burners = Array.from({ length: load }, () => {
    const burner = spawn(process.execPath, [import.meta.filename, "--burn"], { stdio: ["pipe", "ignore", "ignore"], windowsHide: true });
    burner.on("error", (error) => console.log(`a busy process did not start: ${String(error)}`));
    return burner;
  });
  return {
    pids: burners.flatMap((b) => b.pid ?? []),
    alive: () => burners.filter((b) => b.pid !== undefined && b.exitCode === null && b.signalCode === null).length,
    stop: () => burners.forEach((b) => b.kill()),
  };
}

/** The busy process itself. Its standard input ends when its parent is gone, also when that was killed. */
function burn(): Promise<never> {
  process.stdin.once("end", () => process.exit(0)).once("error", () => process.exit(0)).resume();
  const slice = (): void => {
    const until = Date.now() + 100;
    while (Date.now() < until);
    setImmediate(slice);
  };
  slice();
  return new Promise(() => undefined); // main() must not return: its caller ends the process then
}

/** Windows runs services in session 0, which has no screen: a window there can not reach the user. */
export async function hasNoScreen(): Promise<boolean> {
  if (process.platform !== "win32") return false;
  const session = await new Promise<string>((resolve) =>
    execFile("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", "(Get-Process -Id $PID).SessionId"], { timeout: 30_000, windowsHide: true }, (error, out) => resolve(error ? "" : out.trim())),
  );
  return session === "0";
}

async function main(): Promise<void> {
  const { values } = parseArgs({
    options: {
      minutes: { type: "string", default: "12" },
      parallel: { type: "string", default: "6" },
      load: { type: "string", default: "8" },
      modes: { type: "string", default: MODES.join(",") },
      burn: { type: "boolean", default: false },
    },
  });
  if (values.burn) return burn();
  const number = (name: "minutes" | "parallel" | "load", min: number, max: number): number => {
    const n = Number(values[name]);
    if (!Number.isInteger(n) || n < min || n > max) throw new Error(`--${name} must be a whole number from ${min} to ${max}`);
    return n;
  };
  const minutes = number("minutes", 1, 12);
  const parallel = number("parallel", 1, 6);
  const load = number("load", 0, 8);
  const modes = values.modes.split(",").map((name) => {
    const mode = MODES.find((m) => m === name);
    if (!mode) throw new Error(`--modes takes ${MODES.join(", ")}`);
    return mode;
  });
  if (!(await hasNoScreen())) throw new Error("start-check runs only as a Windows service (the CI runner), where no window can reach a screen");

  console.log(`start check: ${minutes} min, ${parallel} at a time, ${load} busy processes beside them, modes ${modes.map((mode) => [mode, ...(SWITCHES[mode] ?? [])].join(" ")).join(", ")}`);
  const burners = startBurners(load);
  let fewest = load;
  const starts: Start[] = [];
  const deadline = Date.now() + minutes * 60_000;
  /** Writes the table so far, in place of the one before. */
  const save = (state: string): string => {
    fewest = Math.min(fewest, burners.alive());
    const text = `${state}: ${starts.length} starts, ${parallel} at a time; at least ${fewest} of ${load} busy processes ran all the time.\n\n${summary(starts)}\n`;
    if (process.env.GITHUB_STEP_SUMMARY) {
      writeFileSync(process.env.GITHUB_STEP_SUMMARY, `### Start check\n\n${text}\nWhat each stuck start was doing is in the log.\n`); // this step's own file
    }
    return text;
  };
  let next = 0;
  let closeTried = false;
  const tryClose = (): boolean => !closeTried && (closeTried = true);
  const progress = setInterval(() => console.log(save("So far")), 60_000);
  try {
    await Promise.all(
      Array.from({ length: parallel }, async () => {
        while (Date.now() < deadline) {
          starts.push(await startOnce(modes[next++ % modes.length]!, { tryClose }));
          save("So far");
        }
      }),
    );
    console.log(save(`Done after ${minutes} min`));
  } finally {
    clearInterval(progress);
    burners.stop();
  }
  // Frozen starts are the finding, not a failure; a mode that never works means the check itself is broken.
  const broken = modes.filter((mode) => !starts.some((s) => s.mode === mode && s.outcome === "ready"));
  if (broken.length) throw new Error(`no start was ever ready in: ${broken.join(", ")}`);
}

if (import.meta.main) {
  main().then(
    () => process.exit(process.exitCode ?? 0), // a launch that never returned must not keep this alive
    (error: unknown) => {
      console.error(error);
      process.exit(1);
    },
  );
}
