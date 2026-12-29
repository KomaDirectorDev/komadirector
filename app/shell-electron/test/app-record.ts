// What is written down about an app that got stuck, before it is killed: how far its launch came, what its
// processes and threads were doing (app-state.ps1, Windows only) and whether its page still drew frames. Every
// function here has a time limit and never throws, so a record can not change how a test ends.
import { execFile } from "node:child_process";
import { appendFileSync, readFileSync } from "node:fs";
import { readFile, readdir } from "node:fs/promises";
import path from "node:path";
import type { Page } from "playwright-core";

/** The file each launch notes its stages in; `Write-HangReport` (the suite hang report) prints it when a suite hangs. */
export const STAGES_FILE = "launch-stages.log";

/** Names that file to child-gone-preload.ts, which adds a line for each child process the app loses. */
export const STAGES_FILE_ENV = "KOMADIRECTOR_TEST_STAGES_FILE";

/** What Electron says about a child process that went away. No path, argument or page text is part of it. */
export interface GoneChild {
  type: string;
  serviceName?: string | undefined;
  reason: string;
  exitCode: number;
}

/** One line of the stages file for a child process that went away at `at`. */
export function goneLine(gone: GoneChild, at: number): string {
  return `${new Date(at).toISOString()} child process gone: ${gone.type}${gone.serviceName ? ` ${gone.serviceName}` : ""}, reason ${gone.reason}, exit code ${gone.exitCode}`;
}

/** The children the app itself knows (`app.getAppMetrics()`), as one line; null when its main process did not answer. */
export function knownChildren(children: { type: string; serviceName?: string | undefined; pid: number; creationTime: number }[] | null, now: number): string {
  if (children === null) return "children the app knows: its main process did not answer";
  return `children the app knows: ${children.map((c) => `${c.type}${c.serviceName ? ` ${c.serviceName}` : ""} ${c.pid} (${((now - c.creationTime) / 1000).toFixed(1)} s old)`).join(", ")}`;
}

/** Reading one app takes 3 to 5 s on a quiet machine. */
const STATE_LIMIT_MS = 20_000;

/** The time each step of one launch was reached. In a file as well: a test file that hangs never prints. */
export class LaunchStages {
  private readonly began = Date.now();
  private readonly lines: string[] = [];
  /** Where the lines are written, also by the app (child-gone-preload.ts). */
  readonly file: string;

  /** `dir`: a folder of this launch that goes away with it. */
  constructor(dir: string) {
    this.file = path.join(dir, STAGES_FILE);
    this.reached("launch called");
  }

  /** Notes that the launch got as far as `stage`. */
  reached(stage: string): void {
    const now = Date.now();
    const line = `${new Date(now).toISOString()} +${now - this.began} ms ${stage}`;
    this.lines.push(line);
    try {
      appendFileSync(this.file, `${line}\n`);
    } catch {
      // the folder is gone: the launch has ended
    }
  }

  /** All stages so far and the children the app has lost, one per line in the order they came. */
  toString(): string {
    return (this.written() ?? this.lines).join("\n");
  }

  /** The lines about child processes the app has lost so far; empty when the folder is gone. */
  lostChildren(): string[] {
    return (this.written() ?? []).filter((line) => line.includes(" child process gone: "));
  }

  private written(): string[] | null {
    try {
      return readFileSync(this.file, "utf8").trimEnd().split("\n");
    } catch {
      return null; // the folder is gone: only what this process noted is left
    }
  }
}

/**
 * How an app under test puts its windows together. `cpu`: with Chromium's --disable-gpu-compositing, because an app
 * whose GPU process goes away while it starts can freeze for good. `product`: as users run it, with the GPU.
 */
export type Compositing = "cpu" | "product";

/** The setting of this run: `KOMADIRECTOR_TEST_COMPOSITING` (`product`: as users run the app), else `cpu`. */
export function compositingOf(value = process.env.KOMADIRECTOR_TEST_COMPOSITING): Compositing {
  if (!value) return "cpu";
  if (value !== "cpu" && value !== "product") throw new Error(`KOMADIRECTOR_TEST_COMPOSITING must be cpu or product, not ${value}`);
  return value;
}

/**
 * Adds a line to the file that the suite hang report names for each attempt of a suite and counts afterwards, so the step
 * summary says how many apps were started, how many froze, how many never showed a window though they had not frozen, and
 * how many showed none and left it open whether they had (`unknown`).
 * Without that file (a local run) it does nothing.
 */
export function noteStart(event: "start" | "frozen" | "no-window" | "unknown", compositing: Compositing): void {
  if (!process.env.KOMADIRECTOR_STARTS_FILE) return;
  try {
    appendFileSync(process.env.KOMADIRECTOR_STARTS_FILE, `${event} ${compositing}\n`);
  } catch (error) {
    console.warn(`launch: this start is not counted: ${String(error)}`);
  }
}

/** Longer than the 30 s the core has to start: the shell logs when that is over, unless it is frozen (core.ts). */
const SILENT_MS = 31_000;

/**
 * What the shell's log says about the start of its app: `waiting` while "core starting" is its last line, `frozen` when
 * it has been for 31 s, `past` when there is more. Before the first line it is `waiting` too.
 */
export function startState(shellLog: string, now: number): "waiting" | "frozen" | "past" {
  const last = shellLog.trimEnd().split("\n").at(-1)!;
  if (last === "" || / main: KomaDirector \S+ starting /.test(last)) return "waiting";
  const starting = /^(\S+) .* main: core starting$/.exec(last);
  if (!starting) return "past";
  return now - Date.parse(starting[1]!) >= SILENT_MS ? "frozen" : "waiting";
}

/**
 * Whether an app whose shell log has no "core starting" froze after that all the same: a core in its log folder
 * says "core ready", and its main process `shellPid` still runs. The shell starts the core just before it logs that line,
 * so only the line is missing (2 of about 63 recorded freezes). `userData` must be a profile of this start alone. For the
 * product check (product-check.ts), which must not take a known freeze for another fault.
 */
export async function frozenWithoutLine(userData: string, shellPid: number): Promise<boolean> {
  const dir = path.join(userData, "logs");
  const names = (await readdir(dir).catch(() => [])).filter((name) => /^core-.*\.log$/.test(name));
  const logs = await Promise.all(names.map((name) => readFile(path.join(dir, name), "utf8").catch(() => "")));
  if (!logs.some((log) => /: core ready on port \d+\r?$/m.test(log))) return false;
  try {
    process.kill(shellPid, 0); // only asks whether it is there
    return true;
  } catch {
    return false;
  }
}

/**
 * Counts one start, and once more as frozen when its shell stays silent (`startState`), also when its test goes on
 * waiting until the whole suite is stopped. A very slow start counts as frozen too. Reads the log every 5 s until the
 * app is past its start, so usually once or twice. It never keeps the process alive.
 */
export class StartWatch {
  private readonly timer: NodeJS.Timeout;
  private readonly userData: string;
  private readonly since: number;
  private readonly compositing: Compositing;
  private readonly onFrozen: (() => void) | undefined;
  private over = false;
  private frozen = false;
  private logged = false;

  /** `since`: when the app with the profile `userData` was launched. `onFrozen`: called once when it counts as frozen; with it, also a start that `frozenWithoutLine` finds after 31 s. */
  constructor(userData: string, since: number, compositing: Compositing, onFrozen?: () => void) {
    [this.userData, this.since, this.compositing, this.onFrozen] = [userData, since, compositing, onFrozen];
    noteStart("start", compositing);
    this.timer = setInterval(() => void this.look(), 5_000).unref();
  }

  /** Reads the log now. */
  async look(): Promise<void> {
    const main = await mainProcess(this.userData, this.since);
    const log = main && (await readFile(path.join(this.userData, "logs", `shell-${main.startedBy}-${main.pid}.log`), "utf8").catch(() => null));
    if (log) this.logged = true;
    if (this.over || !main || log === null) return;
    const state = startState(log.replaceAll("\r", ""), Date.now());
    if (state === "waiting") {
      if (!this.onFrozen || log.includes(" main: core starting") || Date.now() - this.since < SILENT_MS) return;
      if (!(await frozenWithoutLine(this.userData, main.pid)) || this.over) return;
    }
    this.stop();
    if (state === "past") return;
    this.frozen = true;
    noteStart("frozen", this.compositing);
    console.warn(`launch: app ${main.pid} (compositing: ${this.compositing}) has logged nothing for ${SILENT_MS / 1000} s after ${state === "frozen" ? '"core starting"': "its launch, though its core is ready"}: frozen at its start`);
    this.onFrozen?.();
  }

  /**
   * Counts a start whose window never came, unless it is counted as frozen: another fault, seen with a core that was
   * ready. `answered`: whether the main process still did. Without that, or without a shell log, the start is `unknown`.
   */
  noWindow(answered: boolean): void {
    if (!this.frozen) noteStart(answered && this.logged ? "no-window" : "unknown", this.compositing);
  }

  /** The app is gone, or past its start. */
  stop(): void {
    this.over = true;
    clearInterval(this.timer);
  }
}

/** The name of a shell log: the local time the app started at, and its main process's ID (src/log.ts). */
const SHELL_LOG = /^shell-(\d{8}-\d{6})-(\d+)\.log$/;

/** `at` as log files are named: local time, in seconds. */
function logTime(at: number): string {
  const d = new Date(at);
  const pad = (n: number): string => String(n).padStart(2, "0");
  return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
}

/**
 * The main process of the app launched at `since` with the profile `userData`, from the name of its shell log. Null
 * before its first line: the logs of earlier launches in the same profile name processes that have ended.
 */
export async function mainProcess(userData: string, since: number): Promise<{ pid: number; startedBy: string } | null> {
  const names = await readdir(path.join(userData, "logs")).catch(() => []);
  const newest = names.filter((name) => SHELL_LOG.test(name)).sort().at(-1); // named by start time
  const [, startedBy, pid] = (newest && SHELL_LOG.exec(newest)) || [];
  return startedBy && pid && startedBy >= logTime(since) ? { pid: Number(pid), startedBy } : null;
}

/**
 * The processes, CPU times and stacks of the app launched at `since` with the profile `userData`, and the end of its
 * logs. The app goes on afterwards, also when this gives up after `limitMs` (app-state.ps1).
 */
export function appState(userData: string, since: number, limitMs = STATE_LIMIT_MS): Promise<string> {
  return onApp(userData, since, limitMs, ["-Logs", path.join(userData, "logs")]);
}

/** Kills the app launched at `since` with the profile `userData`, and its children. For one without a handle. */
export function killApp(userData: string, since: number): Promise<string> {
  return onApp(userData, since, STATE_LIMIT_MS, ["-Kill"]);
}

/** Runs app-state.ps1 on an app, which checks that the process ID is still the app's. Resolves to its output. */
async function onApp(userData: string, since: number, limitMs: number, more: string[]): Promise<string> {
  if (process.platform !== "win32") return "(app state: read on Windows only)";
  const main = await mainProcess(userData, since);
  if (main === null) return "(app state: no shell log of this launch, so the app never ran its first line)";
  const args = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path.join(import.meta.dirname, "app-state.ps1")];
  return new Promise((resolve) => {
    execFile(
      "powershell.exe",
      [...args, "-ProcessId", String(main.pid), "-StartedBy", main.startedBy, ...more],
      { timeout: limitMs, killSignal: "SIGKILL", windowsHide: true, maxBuffer: 4 * 1024 * 1024 },
      (error, stdout) => resolve(`${stdout.replaceAll("\r\n", "\n").trimEnd()}${error ? `\n(app state: ${error.killed ? `stopped after ${limitMs} ms` : "powershell.exe failed"})` : ""}`),
    );
  });
}

/**
 * Null when the page draws, else a line that says it does not: Playwright's click waits for an element to stay in
 * place over two frames ("stable"), so without frames it waits until its time-out. A page that draws answers after
 * two frames; one that does not is watched for a second.
 */
export async function missingFrames(page: Page): Promise<string | null> {
  if (page.isClosed()) return null;
  let timer: NodeJS.Timeout | undefined;
  const silent = new Promise<"silent">((resolve) => (timer = setTimeout(() => resolve("silent"), 2_000)));
  const count = page.evaluate(
    () =>
      new Promise<{ frames: number; visibility: string }>((resolve) => {
        let frames = 0;
        const done = (): void => resolve({ frames, visibility: document.visibilityState });
        setTimeout(done, 1_000);
        const next = (): void => {
          frames += 1;
          if (frames === 2) done();
          else requestAnimationFrame(next);
        };
        requestAnimationFrame(next);
      }),
  );
  try {
    const seen = await Promise.race([count, silent]);
    if (seen === "silent") return "the page did not answer within 2 s";
    return seen.frames >= 2 ? null : `the page drew ${seen.frames} frames in 1 s (visibilityState ${seen.visibility})`;
  } catch {
    return null; // the page went away meanwhile
  } finally {
    clearTimeout(timer);
    count.catch(() => undefined);
  }
}
