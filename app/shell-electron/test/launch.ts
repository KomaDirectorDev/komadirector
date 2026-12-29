// Launches the built Electron shell for tests through Playwright's Electron driver.
// KOMADIRECTOR_TEST=1 shows the window inactive off screen: it never takes focus. Native dialogs would still
// open on screen, so none is ever shown (../../test/native-dialogs.ts): a test answers the ones it
// expects by replacing `dialog.show*`, any other is cancelled and named in the test output.
// Each launch gets its own config folder (the core's app settings) and Electron user data folder,
// so parallel runs on one machine never share a profile and none touches the user's real one.
// Windows are put together without the GPU, unlike the product, unless `compositing` or the run says otherwise.
import { call, createCoreClient } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import { type ChildProcess, spawnSync } from "node:child_process";
import type { EventEmitter } from "node:events";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import type { Dialog, ElectronApplication, Locator, Page } from "playwright-core";
import { type NativeDialog, bundleForElectron, guardDialogs } from "../../test/native-dialogs.ts";
import { type Compositing, LaunchStages, STAGES_FILE_ENV, StartWatch, appState, compositingOf, knownChildren, mainProcess, missingFrames } from "./app-record.ts";
import { startElectron } from "./electron-start.ts";

const root = path.resolve(import.meta.dirname, "..");

/** child-gone-preload.ts, bundled once for all launches of this process. */
let childGone: Promise<string> | undefined;

export interface CloseOptions {
  /**
   * The test deliberately leaves the app unable to quit (a Save as copy it keeps blocked): ending it with
   * `app.exit()` after the bounded retries is expected and not a failure.
   */
  allowForcedExit?: boolean;
}

export interface Launched {
  app: ElectronApplication;
  page: Page;
  /** Native dialogs no test answered so far, each cancelled without being shown. */
  cancelledDialogs: readonly NativeDialog[];
  /** All that this launch's shell has logged so far; empty before its first line. Readable until `close()`. */
  shellLog(): Promise<string>;
  /** The child processes the app has lost so far, one line each: type, reason and exit code. Readable until `close()`. */
  lostChildren(): string[];
  /** What the app's processes and threads are doing now, and the end of its logs (app-record.ts). */
  state(): Promise<string>;
  /**
   * Quits the app as a user does and removes its folders. Rejects if the app had to be ended by force (the
   * core kept refusing the quit), naming the last refusal and how the process ended, unless
   * `allowForcedExit`; the cleanup still runs.
   */
  close(options?: CloseOptions): Promise<void>;
}

/**
 * A launch that Playwright has not finished by now is stuck (a usual one takes 1 to 5 s): the app is read then,
 * because Playwright kills it itself at its own time-out (3 min).
 */
const LAUNCH_STUCK_MS = 45_000;

/** Why `launch()` failed when the app went away by itself: nothing here had killed it. */
export class AppEnded extends Error {
  /** Null when it is not known, or a signal ended the app. */
  readonly exitCode: number | null;
  /** When `launch()` noticed, before it recorded what is left of the app. */
  readonly at: number;

  constructor(at: number, exitCode: number | null, cause: unknown) {
    super(`the app ended by itself while it started (exit code ${exitCode ?? "unknown"}): ${cause instanceof Error ? cause.message : String(cause)}`, { cause });
    this.name = "AppEnded";
    this.at = at;
    this.exitCode = exitCode;
  }
}

/** Why `launch()` failed when the app ran but its window did not become ready: the app was recorded and killed. */
export class WindowNotReady extends Error {
  /** When `launch()` stopped waiting, before it recorded the app. */
  readonly at: number;

  constructor(at: number, cause: unknown) {
    super(`the app's window did not become ready: ${cause instanceof Error ? cause.message : String(cause)}`, { cause });
    this.name = "WindowNotReady";
    this.at = at;
  }
}

/**
 * `userData`: an existing Electron user data folder to reuse (a restart test); the caller removes it.
 * Otherwise each launch gets a new one that `close()` removes. `preload`: a module (.cjs) to load before the app.
 * `ended`: called at once when the app's process ends and neither `launch()` nor `close()` is ending it; `launch()`
 * itself fails only after it has recorded the app, which can take up to about 25 s. `compositing`: how its windows are put
 * together, whatever the run's setting is. `frozen`: called when the start watch counts the app as frozen, also
 * while `launch()` still waits for it. `executable`: a program to start in place of Electron, to try a start that fails.
 */
export async function launch(env: Record<string, string> = {}, options: { userData?: string; preload?: string; ended?: (at: number, exitCode: number | null) => void; compositing?: Compositing; frozen?: () => void; executable?: string } = {}): Promise<Launched> {
  const config = await mkdtemp(path.join(tmpdir(), "komadirector-electron-"));
  const userData = options.userData ?? (await mkdtemp(path.join(tmpdir(), "komadirector-electron-profile-")));
  const dialogs = await guardDialogs("launch");
  const gonePreload = await (childGone ??= bundleForElectron(path.join(import.meta.dirname, "child-gone-preload.ts")));
  const compositing = options.compositing ?? compositingOf();
  const stages = new LaunchStages(config);
  stages.reached(`compositing: ${compositing}`);
  const since = Date.now();
  const stuck = async (what: string): Promise<void> => {
    const state = await appState(userData, since);
    console.warn(`launch: ${what}; stages:\n${stages.toString()}\n${state}`);
  };
  const started = startElectron({
    ...(options.executable ? { executablePath: options.executable } : {}),
    args: [...(process.platform === "linux" ? ["--no-sandbox"] : []), ...(compositing === "cpu" ? ["--disable-gpu-compositing"] : []), ...dialogs.args, "-r", gonePreload, ...(options.preload ? ["-r", options.preload] : []), root],
    env: {
      ...process.env,
      KOMADIRECTOR_TEST: "1",
      KOMADIRECTOR_CONFIG_DIR: config,
      KOMADIRECTOR_USER_DATA_DIR: userData,
      [STAGES_FILE_ENV]: stages.file,
      ...dialogs.env,
      ...env,
    } as Record<string, string>,
  });
  /** After a start that failed: nobody gets a handle whose `close()` would remove them. */
  const removeFolders = async (): Promise<void> => {
    await rm(config, { recursive: true, force: true, maxRetries: 5 }).catch(() => undefined);
    if (!options.userData) await rm(userData, { recursive: true, force: true, maxRetries: 5 }).catch(() => undefined);
  };
  const watch = new StartWatch(userData, since, compositing, options.frozen);
  started.catch(() => dialogs.read()); // a dialog can be why the app did not start
  const slow = setTimeout(() => void stuck(`Playwright has not finished starting the app after ${LAUNCH_STUCK_MS} ms`), LAUNCH_STUCK_MS);
  const app = await started
    .catch(async (error: unknown) => {
      watch.stop();
      const at = Date.now();
      // Playwright's own time-out kills the app too, and then names its exit as well.
      const exit = /process did exit: exitCode=(\d+)/.exec(String(error));
      clearTimeout(slow); // its record would read folders that are gone
      console.warn(`launch: the app did not start; stages:\n${stages.toString()}\nshell log:\n${await shellLogTail(userData)}`);
      await removeFolders();
      throw exit && !/Timeout \d+ms exceeded/.test(String(error)) ? new AppEnded(at, Number(exit[1]), error) : error;
    })
    .finally(() => clearTimeout(slow));
  stages.reached("debugger connected, the app may start"); // when the app ran its own first line: see its log
  app.context().on("dialog", leaveUnloadToShell);
  // At exit, Electron's Node waits until Playwright's debugger lets go and says so on stderr. A slow quit
  // reports whether that line came, to tell a debugger that stays attached from a slow exit.
  let debuggerWait = false;
  let tail = "";
  const child = app.process();
  dialogs.watch(child);
  let ending = false;
  let endedAt: number | null = null;
  const gone = (): void => {
    watch.stop();
    if (ending) return;
    endedAt = Date.now();
    options.ended?.(endedAt, child.exitCode);
  };
  if (child.exitCode !== null || child.signalCode !== null) gone();
  else child.once("exit", gone);
  child.stderr?.on("data", (chunk: Buffer) => {
    tail = (tail + chunk.toString()).slice(-200); // the line can be split between two chunks
    if (tail.includes("Waiting for the debugger to disconnect")) debuggerWait = true;
  });
  let page: Page | undefined;
  try {
    page = await app.firstWindow();
    stages.reached("first window");
    await page.waitForFunction(() => "komaDirectorShell" in window);
    stages.reached("window ready");
  } catch (error) {
    // The caller gets no handle to close, and a running app keeps the test file from ending: the failure
    // would show only as a hang of the whole suite. End the app, say how far it came, and fail.
    console.warn(`launch: the app started but its window did not become ready; shell log:\n${await shellLogTail(userData)}`);
    const at = Date.now();
    // Read before the kill below. An app that is going away closes its page first and may need seconds to end.
    const closing = /has been closed/.test(String(error));
    const ended = await exitsWithin(child, closing ? 15_000 : 1_000);
    ending = !ended;
    let answered = false;
    if (!ended) {
      // Which children the app believes it has, beside the ones Windows lists below: starts whose window never came
      // had no network process, or one that began 25 s late (2026-12-24).
      const children = await within(app.evaluate(({ app: electronApp }) => electronApp.getAppMetrics().map(({ type, serviceName, pid, creationTime }) => ({ type, serviceName, pid, creationTime }))), ANSWER_MS);
      answered = children !== null;
      console.warn(`launch: ${knownChildren(children, Date.now())}`);
    }
    await stuck(ended ? "the app has ended by itself" : "the app before it is killed");
    await watch.look(); // the last chance to count it
    if (!ended && page === undefined) watch.noWindow(answered);
    watch.stop();
    killTree(child);
    await removeFolders();
    throw ended ? new AppEnded(endedAt ?? at, child.exitCode, error) : new WindowNotReady(at, error);
  }
  return {
    app,
    page,
    lostChildren: () => stages.lostChildren(),
    cancelledDialogs: dialogs.cancelled,
    async shellLog() {
      const main = await mainProcess(userData, since);
      return main ? readFile(path.join(userData, "logs", `shell-${main.startedBy}-${main.pid}.log`), "utf-8") : "";
    },
    state: () => appState(userData, since),
    async close(closeOptions: CloseOptions = {}) {
      let forced: string | null;
      ending = true;
      // A click that timed out on "stable" leaves a page that draws nothing: say so while the page is there.
      const frozen = await missingFrames(page);
      if (frozen !== null) console.warn(`launch: ${frozen}; a click waits for frames`);
      const lost = stages.lostChildren(); // before the quit: every child goes away with the app
      if (lost.length) console.warn(`launch: the app lost child processes while it ran:\n${lost.join("\n")}`);
      try {
        forced = await quit(app, userData, since, () => debuggerWait);
      } finally {
        watch.stop();
        await rm(config, { recursive: true, force: true, maxRetries: 5 });
        if (!options.userData) await rm(userData, { recursive: true, force: true, maxRetries: 5 });
      }
      if (forced !== null && !closeOptions.allowForcedExit) {
        throw new Error(`launch: the app did not quit and was ended by force (${forced})`);
      }
    },
  };
}

/**
 * Leaves a page's `beforeunload` to the shell, which answers it at once and shows nothing (`will-prevent-unload`).
 * Playwright takes it for a dialog on screen. When nobody listens it tries to accept it, finds none, and the error fails
 * whatever test runs then: any quit while a setting is still being saved could do that. Listens to the
 * whole app, so also to a window that opens later. Any other dialog without a listener of the test is dismissed, as
 * Playwright does.
 */
function leaveUnloadToShell(dialog: Dialog): void {
  if (dialog.type() === "beforeunload") {
    console.info("launch: the page asks for time before it closes; the shell answers it");
    return;
  }
  // Called before the page's own listeners, so one added with `once` still counts. A page is a Node-like emitter; its types leave this out.
  const page = dialog.page() as unknown as Pick<EventEmitter, "listenerCount"> | null;
  if ((page?.listenerCount("dialog") ?? 0) === 0) void dialog.dismiss().catch(() => undefined); // the page may be gone
}

/** Kills the app and what it started. On Windows Playwright's child is a shell, so the whole tree is named. */
function killTree(child: ChildProcess): void {
  if (process.platform === "win32" && child.pid !== undefined) spawnSync("taskkill", ["/T", "/F", "/PID", String(child.pid)], { stdio: "ignore" });
  else child.kill("SIGKILL");
}

/** Whether `child` has ended, or does so within `ms`. */
async function exitsWithin(child: ChildProcess, ms: number): Promise<boolean> {
  if (child.exitCode !== null || child.signalCode !== null) return true;
  return new Promise((resolve) => {
    const settle = (done: boolean) => (): void => {
      clearTimeout(timer);
      child.off("exit", exited);
      resolve(done);
    };
    const exited = settle(true);
    const timer = setTimeout(settle(false), ms);
    child.once("exit", exited);
  });
}

/** What `answer` resolves to, or null when it fails or takes longer than `ms`: a stuck main process never answers. */
async function within<T>(answer: Promise<T>, ms: number): Promise<T | null> {
  let timer: NodeJS.Timeout | undefined;
  const late = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), ms)));
  try {
    return await Promise.race([answer.catch(() => null), late]);
  } finally {
    clearTimeout(timer);
  }
}

/** How long the main process may take to answer while it quits. */
const ANSWER_MS = 5_000;

/** How long the page and the core may take to name the jobs a teardown gives up: well within one quit (`QUIT_ATTEMPT_MS`). */
const JOBS_READ_MS = 2_000;

/** The last lines of the shell's newest log file (redacted when written, docs/logging.md); never rejects. */
async function shellLogTail(userData: string, lines = 15): Promise<string> {
  try {
    const dir = path.join(userData, "logs");
    // Named by start time and pid, so the last name is the newest launch.
    const newest = (await readdir(dir)).filter((name) => name.startsWith("shell-")).sort().at(-1);
    if (!newest) return "(no shell log)";
    return (await readFile(path.join(dir, newest), "utf-8")).trimEnd().split("\n").slice(-lines).join("\n");
  } catch (error) {
    return `(shell log not readable: ${error instanceof Error ? error.message : String(error)})`;
  }
}

/** How long one quit may take before `quit` asks again: the core's graceful stop is bounded well below it. */
const QUIT_ATTEMPT_MS = 20_000;

/**
 * Quits the app the way a user does, and asks again while the core refuses. A quit right after a test
 * started New, Open or Close meets a project transition, and the core refuses it (`busy`, `stale`) and
 * leaves the app open, as it should for a user; a test that just ends would wait for the exit forever.
 * Jobs still under way are asked about in the page: a teardown gives them up (`giveUpJobs`).
 * A shell that still refuses after the last attempt (a test failed mid-transition, or Save as still
 * copies) is ended with `app.exit()`, which skips the refusing quit, and its core is killed; the shell is
 * killed too if even that does not end it: a test's teardown must never wait forever. Playwright's
 * `close()` then only tidies up. Resolves to null after a normal quit, else to what the forced exit was
 * (the core's last refusal and how the process ended), which `close()` reports as a failure.
 */
async function quit(app: ElectronApplication, userData: string, since: number, debuggerWait: () => boolean): Promise<string | null> {
  let child: ChildProcess;
  try {
    child = app.process();
  } catch {
    // Closed already (a test closed it, then its teardown closes again).
    await app.close().catch(() => undefined);
    return null;
  }
  let done = false;
  for (let attempt = 1; attempt <= 3 && !done; attempt++) {
    await within(app.evaluate(({ app: electronApp }) => electronApp.quit()), ANSWER_MS);
    const answering = new AbortController();
    void giveUpJobs(app, answering.signal);
    done = await exitsWithin(child, QUIT_ATTEMPT_MS).finally(() => answering.abort());
    if (!done) {
      // The shell's own lines say which step the quit is at: a refusal, the core's stop, or no quit at all.
      console.warn(`launch: the app did not quit within ${QUIT_ATTEMPT_MS} ms (attempt ${attempt}; exit waits for the debugger: ${debuggerWait() ? "yes" : "no"}); shell log:\n${await shellLogTail(userData)}`);
    }
  }
  let forced: string | null = null;
  if (!done) {
    console.warn(`launch: the core kept refusing the quit; ending the app and its core\n${await appState(userData, since)}`);
    const refusal = await within(
      app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { coreRefusal(): string | null } }).__komaDirectorTest.coreRefusal()),
      ANSWER_MS,
    );
    // app.exit() skips the quit handlers that stop the core, so the core is ended here.
    const core = await within(corePid(app), ANSWER_MS);
    await within(app.evaluate(({ app: electronApp }) => electronApp.exit(0)), ANSWER_MS);
    if (core !== null) {
      try {
        process.kill(core);
      } catch {
        // already gone
      }
    }
    if (!(await exitsWithin(child, 10_000))) {
      console.warn("launch: the app did not exit; killing it");
      killTree(child);
      await exitsWithin(child, 10_000);
    }
    forced = `last refusal ${refusal ?? "unknown"}, exit code ${String(child.exitCode)}, signal ${String(child.signalCode)}`;
  }
  await within(app.close(), 10_000);
  return forced;
}

/**
 * What the question at a teardown is about: its title, and the plugins and states of the jobs the core lists. A job
 * the page shows but the core does not list is stuck in the page. Without user text or paths; never rejects.
 */
async function jobsGivenUp(page: Page, title: Locator): Promise<string> {
  const listed = await within((async () => {
    const endpoint = await page.evaluate(async () => {
      const w = window as unknown as { komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> } };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    if (!endpoint) return null;
    return (await call(createCoreClient(endpoint).api.GET("/jobs"))).jobs.filter((job) => job.state === "queued" || job.state === "running");
  })(), JOBS_READ_MS);
  const asked = await within(title.textContent({ timeout: JOBS_READ_MS }), JOBS_READ_MS);
  const core = listed ? `${listed.length} unfinished (${listed.map((job) => `${job.pluginId} ${job.state}`).join(", ") || "none"})` : "no answer";
  return `the page says "${asked ?? "unknown"}", the core lists: ${core}`;
}

/** Answers the question whether the end of the app may cancel jobs with yes, if it comes up before `signal`. */
async function giveUpJobs(app: ElectronApplication, signal: AbortSignal): Promise<void> {
  while (!signal.aborted) {
    for (const page of app.windows()) {
      const question = page.getByTestId("switch-with-jobs").filter({ hasText: "Closing the app" });
      const asked = await question.count().catch(() => 0); // the page may be gone
      if (asked === 0 || signal.aborted) continue;
      // A warning, so that a job stuck as running is seen and not answered away.
      console.warn(`launch: jobs are given up to quit; ${await jobsGivenUp(page, question.getByRole("heading"))}`);
      await question.getByRole("button", { name: /continue$/i }).click({ timeout: 5_000 }).catch(() => undefined);
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
}

/** The core's process ID as the main process knows it (test mode hook). */
export function corePid(app: ElectronApplication): Promise<number | null> {
  return app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { corePid(): number | null } }).__komaDirectorTest.corePid());
}

/** Content-Security-Policy violations the UI logged so far (test mode hook). */
export function cspViolations(app: ElectronApplication): Promise<string[]> {
  return app.evaluate(() => (globalThis as unknown as { __komaDirectorTest: { cspViolations(): string[] } }).__komaDirectorTest.cspViolations());
}
