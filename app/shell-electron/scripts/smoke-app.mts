// The checks of smoke-installed.mts, apart from its command line so that a test can run them on a stand-in for the app.
// Each step says when it begins and has a time limit, and all of them together have one: an app that freezes while it
// starts makes the check fail within minutes and name the step, instead of using up the CI step's time in silence.
import { type ChildProcess, execFile, spawn, spawnSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { type Browser, type Page, chromium } from "playwright-core";
import { terminate } from "../src/core.ts";

/**
 * Bundled by default (core/packaging/build-bundle.ps1): render.webcodecs runs on the app's own
 * Electron; the komadirector-builtin plugins run in the core with the bundle's numpy and OpenCV.
 */
const BUNDLED_PLUGINS = ["render.webcodecs", "segment.opencv", "preprocess.bubbles-heuristic", "prompt.template"];

/** How long each step may take, in milliseconds. A passing check on the CI runner took 16 s in all. */
export interface SmokeLimits {
  /** Until the app's debugging port answers. A frozen app opens the port and may then never answer. */
  connect: number;
  /** Until the app has a window, and until its page has loaded: each. */
  window: number;
  /** Longer than the 60 s the page itself waits for the core. */
  core: number;
  /** Each request to the core. The render plugin starts its own Electron for its answer. */
  request: number;
  /** All steps together. The CI step has 15 min, of which building the bundle and the app took under 5. */
  total: number;
  /** Reading a stuck app before it is killed. */
  record: number;
}

const LIMITS: SmokeLimits = { connect: 60_000, window: 30_000, core: 75_000, request: 75_000, total: 300_000, record: 25_000 };

/** One connection attempt: shorter than `connect`, so that a request that got lost is not the only one. */
const ATTEMPT_MS = 15_000;

/** Resolves or rejects as `work` does, or rejects after `ms`: a frozen app never answers. */
async function within<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  const late = new Promise<never>((_, reject) => (timer = setTimeout(() => reject(new Error(`no answer within ${Math.round(ms / 1000)} s`)), ms)));
  try {
    return await Promise.race([work, late]);
  } finally {
    clearTimeout(timer);
  }
}

/** Connects to the app's debugging port, again and again until `signal` says that the time is over. */
async function connect(port: number, signal: AbortSignal): Promise<Browser> {
  let said = "";
  for (;;) {
    try {
      return await chromium.connectOverCDP(`http://127.0.0.1:${port}`, { timeout: ATTEMPT_MS });
    } catch (error) {
      if (signal.aborted) throw error;
      // Refused until the port is open; anything else, such as a time-out, is worth a line. Each reason once.
      const reason = String(error).split("\n")[0]!;
      if (reason !== said) console.log(`smoke: not connected yet: ${reason}`);
      said = reason;
      await sleep(500);
    }
  }
}

/** The app's first window. */
async function firstPage(browser: Browser, signal: AbortSignal): Promise<Page> {
  for (;;) {
    const page = browser.contexts().flatMap((c) => c.pages())[0];
    if (page) return page;
    if (signal.aborted) throw new Error("no window");
    await sleep(250);
  }
}

/** What the page learns from the shell about its core. */
interface CoreStatus {
  state: string;
  message: string | null;
  endpoint?: { baseUrl: string; token: string } | null;
}

/** Asks the shell for the core's state until it is neither starting nor stopped, at most 60 s. */
function coreStatus(page: Page): Promise<CoreStatus> {
  return page.evaluate(async () => {
    type Status = { state: string; message: string | null; endpoint?: { baseUrl: string; token: string } | null };
    const shell = (globalThis as unknown as { komaDirectorShell: { invoke: (c: string, a?: unknown) => Promise<{ ok: boolean; value?: Status }> } }).komaDirectorShell;
    for (let i = 0; i < 120; i++) {
      const result = await shell.invoke("core.status", null);
      if (result.value && result.value.state !== "starting" && result.value.state !== "stopped") return result.value;
      await new Promise((r) => setTimeout(r, 500));
    }
    return { state: "timeout", message: null, endpoint: null } as Status;
  });
}

/**
 * What a stuck app is doing, read before it is killed: its processes, its stacks and the end of its logs. Uses the
 * tests' reader (test/app-state.ps1: no dump, no command line, redacted logs); Windows only. Never fails.
 */
function recordApp(pid: number, logs: string, limitMs: number): Promise<string> {
  if (process.platform !== "win32") return Promise.resolve("(app state: read on Windows only)");
  const script = path.join(import.meta.dirname, "..", "test", "app-state.ps1");
  return new Promise((resolve) => {
    execFile(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script, "-ProcessId", String(pid), "-Logs", logs],
      { timeout: limitMs, killSignal: "SIGKILL", windowsHide: true, maxBuffer: 4 * 1024 * 1024 },
      (error, stdout) => resolve(`${stdout.replaceAll("\r\n", "\n").trimEnd()}${error ? `\n(app state: ${error.killed ? `stopped after ${limitMs} ms` : "powershell.exe failed"})` : ""}`),
    );
  });
}

/**
 * Starts the app off screen with a temporary profile, checks it and ends it. Resolves to whether every check passed;
 * what failed, and at which step, is in the output. `command`: the executable, and arguments to put before the app's.
 * `cpuCompositing`: start it with Chromium's --disable-gpu-compositing, which is not what users run.
 */
export async function smokeApp(command: [string, ...string[]], options: { cpuCompositing?: boolean; limits?: Partial<SmokeLimits> } = {}): Promise<boolean> {
  const limits = { ...LIMITS, ...options.limits };
  const port = 9300 + Math.floor(Math.random() * 600);
  const profile = await mkdtemp(path.join(tmpdir(), "komadirector-smoke-"));
  const userData = path.join(profile, "electron");
  const began = Date.now();
  const say = (line: string): void => console.log(`smoke +${((Date.now() - began) / 1000).toFixed(1)} s: ${line}`);

  say(`starting the app, compositing: ${options.cpuCompositing ? "cpu" : "product"}`);
  const [exe, ...before] = command;
  const child: ChildProcess = spawn(exe, [...before, `--remote-debugging-port=${port}`, `--user-data-dir=${userData}`, ...(options.cpuCompositing ? ["--disable-gpu-compositing"] : [])], {
    env: { ...process.env, KOMADIRECTOR_TEST: "1", KOMADIRECTOR_CONFIG_DIR: path.join(profile, "config") },
    stdio: ["ignore", "inherit", "inherit"],
  });
  const gone = new Promise<never>((_, reject) => {
    child.once("error", (error) => reject(new Error(`the app did not start: ${error.message}`)));
    child.once("exit", (code, signal) => reject(new Error(`the app ended by itself (exit code ${code ?? signal ?? "unknown"})`)));
  });
  gone.catch(() => undefined); // also ends when this ends it, and nobody waits then

  /** Runs one step: says that it begins, and fails with its name when it fails, takes too long or the app goes away. */
  const step = async <T,>(name: string, limitMs: number, work: (signal: AbortSignal) => Promise<T>): Promise<T> => {
    const ms = Math.max(0, Math.min(limitMs, began + limits.total - Date.now()));
    const over = new AbortController();
    say(name);
    const working = work(over.signal);
    working.catch(() => undefined); // given up: nobody waits for it any more
    try {
      return await within(Promise.race([working, gone]), ms);
    } catch (error) {
      throw new Error(`smoke: failed at "${name}": ${error instanceof Error ? error.message : String(error)}`, { cause: error });
    } finally {
      over.abort();
    }
  };

  let failed = false;
  try {
    const browser = await step("connect to the app", limits.connect, (signal) => connect(port, signal));
    const page = await step("find the window", limits.window, (signal) => firstPage(browser, signal));
    await step("load the UI", limits.window, () => page.waitForLoadState("load"));
    const url = page.url();
    if (!url.startsWith("komadirector://ui/")) throw new Error(`unexpected UI URL ${url}`);
    console.log(`ui: ${url}`);
    const status = await step("wait for the core", limits.core, () => coreStatus(page));
    console.log(`core: ${status.state}${status.message ? ` (${status.message})` : ""}`);
    if (status.state !== "ready") failed = true;
    if (status.endpoint) {
      const { baseUrl, token } = status.endpoint;
      const get = async <T,>(at: string): Promise<T> => (await (await fetch(`${baseUrl}${at}`, { headers: { Authorization: `Bearer ${token}` } })).json()) as T;
      const listed = await step("list the plugins", limits.request, () => get<{ plugins: { id: string }[] }>("/plugins"));
      const ids = listed.plugins.map((p) => p.id);
      console.log(`plugins: ${ids.join(", ")}`);
      for (const id of BUNDLED_PLUGINS) {
        if (!ids.includes(id)) {
          console.error(`${id} is not listed`);
          failed = true;
          continue;
        }
        const health = await step(`check ${id}`, limits.request, () => get<{ status: string; message: string }>(`/plugins/${id}/health`));
        console.log(`${id}: ${health.status} (${health.message})`);
        if (health.status !== "ok") failed = true;
      }
    }
    await within(browser.close(), 10_000).catch(() => undefined);
  } catch (error) {
    console.error(error);
    failed = true;
    const running = (): boolean => child.pid !== undefined && child.exitCode === null && child.signalCode === null;
    if (running()) {
      say("recording the app before it is killed");
      console.log(await recordApp(child.pid!, path.join(userData, "logs"), limits.record));
      // The core too: a frozen shell can not stop it any more. Looked at again, because the record takes up to 25 s: the
      // ID of an app that ended meanwhile may belong to another process now, which must be left alone.
      if (!running()) say("the app ended by itself while it was recorded");
      else if (process.platform === "win32") spawnSync("taskkill.exe", ["/T", "/F", "/PID", String(child.pid)], { stdio: "ignore", windowsHide: true, timeout: 10_000 });
    }
  }
  if (child.pid !== undefined && !(await terminate(child, 5_000))) say("the app is still running after it was killed");
  try {
    await within(rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 500 }), 60_000);
  } catch (error) {
    console.error("smoke: the temporary profile was not removed:", error);
    failed = true;
  }
  say(failed ? "failed" : "passed");
  return !failed;
}
