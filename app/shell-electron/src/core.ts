/**
 * Launches the Python core sidecar (core/AGENTS.md, "Local API") and tracks its status.
 * Plain Node, no Electron: the mock shell's tests reuse it (`@komadirector/shell-electron/core`).
 *
 * A core that crashes after it was ready is restarted automatically, at most `maxRestarts` times
 * within `restartWindowMs`; after that it stays `failed` until `restart()` is called. A core that
 * fails to start is not retried automatically (the cause, such as a missing Python, would repeat).
 *
 * With `untitled` (the desktop app) the core announces every project switch on stdout, and a core
 * started again by the same `CoreProcess` reopens the project that was open, or none, instead of
 * the launch choice that `project.reopenLast` steers.
 *
 * Each announcement names the project's opening (docs/design/project-opening.md): the shell keeps the
 * running core's `{opening, folder}` (`opening`, `openProject`), ties the Save as state to that opening
 * (`saving`), and names it when it asks the core to stop, so a quit or an update confirmed for one
 * project never stops another (`stop`, `stopForUpdate`). The folder survives a crash only as the hint
 * for the restart; the new core mints a new opening.
 */
import type { CoreEndpoint, CoreStatus } from "@komadirector/shell-contract";
import { type ChildProcess, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync } from "node:fs";
import path from "node:path";
import { createInterface } from "node:readline";

/** How `CoreProcess` launches and stops the Python core sidecar. */
export interface CoreLaunchOptions {
  /** The core's Python interpreter: a development venv's, or the bundle's own runtime. */
  python: string;
  /** Interpreter options before `-m komadirector` (the bundle runs isolated: `-I`). */
  pythonArgs?: string[];
  /** Working directory for the core process. */
  cwd: string;
  /** Browser origins the core's CORS and WebSocket checks allow. */
  allowOrigins?: string[];
  /**
   * A release shell that can install updates: the core accepts `shutdown-if-idle`
   * (`--update-shutdown`) and its exit is read on `close`, after its last stdout line, so
   * `stopForUpdate` sees the acknowledgement. Every core gets the control pipe (`--shell-stdin`)
   * either way: `stop()` asks it to shut down gracefully on it.
   */
  updateShutdown?: boolean;
  /** Start with an untitled project open (`serve --untitled`): the desktop app's launch. */
  untitled?: boolean;
  env?: NodeJS.ProcessEnv;
  /** How long to wait for the ready line. */
  timeoutMs?: number;
  /** Automatic restarts after crashes allowed within `restartWindowMs` (default 3; 0 disables). */
  maxRestarts?: number;
  restartWindowMs?: number;
  /**
   * How long `stop()` waits for a ready core to finish its graceful shutdown (cancel jobs, record
   * them, let a Save as finish) before it kills it (default `QUIT_GRACE_MS`).
   */
  gracefulStopMs?: number;
  /** How long `stop()` waits after the forced terminate before the hard kill (default 5 s). */
  stopTimeoutMs?: number;
  /**
   * Runs once the core has answered and before it is reported `ready` (the secret hand-over),
   * on every launch. It should not throw; the core is reported ready when it settles either way.
   */
  onReady?: (endpoint: CoreEndpoint) => Promise<void>;
}

/** After the forced kill, how long `terminate` still waits for the exit before giving up. */
const KILL_WAIT_MS = 2_000;

/** How long a shutdown waits for a core that has just become ready to announce its project (`openingNow`). */
const ANNOUNCE_WAIT_MS = 2_000;

/**
 * How long `stop()` waits for the core's graceful shutdown before it kills it. The core
 * itself gives cancelled jobs and a Save as in progress about 4 s each (api/state.py), so quitting
 * never takes much longer than that even when the core does not answer.
 */
export const QUIT_GRACE_MS = 10_000;

/**
 * How `stop()` ended the core: it shut down by itself, it was killed, or there was none; `refused`: the
 * core refused a shutdown named for an opening (`StopOptions.keepOnRefusal`) and keeps running.
 */
export type StopOutcome = "graceful" | "killed" | "none" | "refused";

/** How `stop()` asks a ready core to shut down. */
export interface StopOptions {
  /**
   * The opening the user confirmed the quit for (`none`: no project). The core refuses the shutdown
   * when another opening is open by then (`stale`), while Save as copies (`saving`) or while a project
   * opens or closes (`busy`). Unset: the shutdown names no opening (process recovery, restart).
   */
  expected?: string;
  /** On a refusal, leave the core running and resolve `refused` (the quit); else wait and kill as before. */
  keepOnRefusal?: boolean;
}

/**
 * Why the core refused a shutdown (`shutdown-busy`'s `reason`), in the user's words. `update`: the
 * refusal is of the update restart's idle shutdown.
 */
export function shutdownRefusalMessage(reason: string | null, update: boolean | "restart"): string {
  const retry = update === "restart" ? "before restarting the core" : update ? "before restarting for the update" : "before quitting";
  switch (reason) {
    case "jobs":
      return `Finish or cancel queued and running jobs ${retry}.`;
    case "saving":
      return `The project is still being saved to a new folder. Wait for Save as to finish ${retry}.`;
    case "stale":
      return "The open project changed in the meantime. Check it and try again.";
    case "busy":
      // Any running operation the shutdown could not wait out (a project opening, saving or closing, or a
      // change still finishing), not only a lifecycle one.
      return "The core is still finishing an operation. Try again in a moment.";
    default:
      return "The core is busy. Try again in a moment.";
  }
}

/** The project the running core announced: its opening (`none`: no project) and folder. */
export interface AnnouncedProject {
  opening: string | undefined;
  folder: string | null;
}

/**
 * Asks `child` to exit, kills it if it is still running after `graceMs`, and never waits forever.
 * Resolves true once the process has exited, false if it still had not after the kill.
 */
export async function terminate(child: ChildProcess, graceMs: number): Promise<boolean> {
  if (child.exitCode !== null || child.signalCode !== null) return true;
  const exited = new Promise<true>((resolve) => child.once("exit", () => resolve(true)));
  const after = (ms: number): Promise<false> =>
    new Promise((resolve) => setTimeout(() => resolve(false), ms).unref());
  child.kill(); // SIGTERM; on Windows this already terminates the process
  if (await Promise.race([exited, after(graceMs)])) return true;
  child.kill("SIGKILL");
  return Promise.race([exited, after(KILL_WAIT_MS)]);
}

/** Python of the development checkout (`uv sync` in core/), or `KOMADIRECTOR_CORE_PYTHON`. */
export function developmentCore(coreDir: string): { python: string; cwd: string } {
  const override = process.env.KOMADIRECTOR_CORE_PYTHON;
  if (override) return { python: override, cwd: coreDir };
  const candidates = [path.join(coreDir, ".venv", "Scripts", "python.exe"), path.join(coreDir, ".venv", "bin", "python")];
  return { python: candidates.find((p) => existsSync(p)) ?? candidates[candidates.length - 1]!, cwd: coreDir };
}

/** File name of the bundle's interpreter, relative to the bundle folder. */
export function bundlePython(bundleDir: string, platform: NodeJS.Platform = process.platform): string {
  return platform === "win32" ? path.join(bundleDir, "python.exe") : path.join(bundleDir, "bin", "python3");
}

/**
 * The bundled core (`core/packaging/build-bundle.ps1`): an embedded Python runtime with the
 * core installed, so no Python is needed on the machine. Started isolated (`-I`): PYTHONPATH,
 * PYTHONHOME and the user's site-packages of a Python the user may have installed are ignored.
 */
export function bundledCore(bundleDir: string, platform: NodeJS.Platform = process.platform): {
  python: string;
  pythonArgs: string[];
  cwd: string;
} {
  return { python: bundlePython(bundleDir, platform), pythonArgs: ["-I"], cwd: bundleDir };
}

/**
 * Which core to start: a packaged app's bundle (`resourcesBundle`, the bundle shipped in the app's
 * resources), else `KOMADIRECTOR_CORE_BUNDLE` (a built bundle, to try one from a checkout), else the
 * development checkout (`developmentCore`).
 */
export function chooseCore(
  coreDir: string,
  resourcesBundle: string | null,
): { python: string; pythonArgs?: string[]; cwd: string } {
  if (resourcesBundle) return bundledCore(resourcesBundle);
  const bundle = process.env.KOMADIRECTOR_CORE_BUNDLE;
  if (bundle) return bundledCore(path.resolve(bundle));
  return developmentCore(coreDir);
}

/**
 * Why the core last failed, for the log: a fixed category and, when known, an OS error code
 * (`ENOENT`), an exit code or a signal. Never a path or an OS message: those stay in the status
 * message, which the log keeps only in diagnostic mode.
 */
export interface CoreFailure {
  kind: "spawn-error" | "start-timeout" | "exit-before-ready" | "crash" | "too-many-crashes" | "update-shutdown";
  code: string | number | null;
}

/** The shutdowns the coordinator runs one at a time (`CoreProcess.coordinate`). */
type ShutdownKind = "restart" | "update" | "quit";

export class CoreProcess {
  /** The last failure's category (see `CoreFailure`); null until the core fails. */
  failure: CoreFailure | null = null;
  private child: ChildProcess | null = null;
  private current: CoreStatus = { state: "stopped", endpoint: null, message: "not started" };
  private readonly listeners = new Set<(status: CoreStatus) => void>();
  private pending: Promise<CoreStatus> | null = null;
  private crashes: number[] = [];
  private restartTimer: ReturnType<typeof setTimeout> | null = null;
  /** Settles the launch in progress when `stop()` is called before the core is ready. */
  private abortLaunch: ((message: string) => void) | null = null;
  /**
   * The one reply slot of the shutdown coordinator: the attempt running now (a restart's
   * or quit's `shutdown`, an update's `shutdown-if-idle`) and the core it asked. Only one attempt runs at a
   * time, so a `shutdown-busy` or `shutdown-accepted` line always answers the attempt that asked.
   */
  private shutdownReply: { child: ChildProcess; handle: (event: string, reason: string | null) => void } | null = null;
  /** The core an update asked to shut down: its close handler settles the update, so its exit is not a crash. */
  private updating: ChildProcess | null = null;
  /** The folder of the project the last core announced as open: null for none, undefined before any. */
  private openFolder: string | null | undefined = undefined;
  /** The opening the running core last announced (`none`: no project); undefined before it announced one. */
  private announcedOpening: string | undefined = undefined;
  /** The first opening the running core announced: the project it started with (`startOpening`). */
  private firstOpening: string | undefined = undefined;
  /** The project announced last by any core; unlike `announcedOpening` it outlives the core that announced it. */
  private lastAnnounced: AnnouncedProject | null = null;
  /** An ended core's last opening -> the opening the next core gave the same project (`openingNow`). */
  private readonly reopenedAs = new Map<string, string>();
  /** The opening a Save as in progress belongs to, from the core's `saving` line; null when none. */
  private savingFor: string | null = null;
  private readonly projectListeners = new Set<(project: AnnouncedProject) => void>();
  /** The core a quit asked to shut down while it may still refuse: its exit is not a crash. */
  private stopping: ChildProcess | null = null;

  private readonly options: CoreLaunchOptions;

  constructor(options: CoreLaunchOptions) {
    this.options = options;
  }

  get status(): CoreStatus {
    return this.current;
  }

  /** The project the core last announced as open (null: none; undefined: not known yet). */
  get openProject(): string | null | undefined {
    return this.openFolder;
  }

  /**
   * The opening the running core last announced (`none` when no project is open), or undefined while it
   * has not announced one yet, after a crash, or with an older core. Unknown is not the same as `none`.
   */
  get opening(): string | undefined {
    return this.child !== null ? this.announcedOpening : undefined;
  }

  /**
   * The opening of the project the running core started with (after a restart, the one open before it), or
   * undefined like `opening`. It stays the same when a client opens another project, so a quit from a page that
   * has not shown any project yet does not stop one opened meanwhile.
   */
  get startOpening(): string | undefined {
    return this.child !== null ? this.firstOpening : undefined;
  }

  /**
   * True while the running core is copying the open project for Save as (`{"event":"saving"}`):
   * the shell keeps the app open until it ends. Only a Save as of the announced opening counts; false
   * when no core runs.
   */
  get saving(): boolean {
    return this.child !== null && this.savingFor !== null && this.savingFor === this.announcedOpening;
  }

  /** Calls `listener` with every project the running core announces (New, Open, Close, Save as, startup). */
  onProject(listener: (project: AnnouncedProject) => void): () => void {
    this.projectListeners.add(listener);
    return () => this.projectListeners.delete(listener);
  }

  /** Process ID of the running core (tests use it to simulate a crash). */
  get pid(): number | null {
    return this.child?.pid ?? null;
  }

  onStatus(listener: (status: CoreStatus) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /** Starts the core; resolves once it is ready or failed. Concurrent calls share one launch. */
  start(): Promise<CoreStatus> {
    if (this.current.state === "ready") return Promise.resolve(this.current);
    this.pending ??= this.launch().finally(() => (this.pending = null));
    return this.pending;
  }

  /**
   * Stops the core and starts it again. `expected` names the opening on screen when the user asked.
   * A live (ready) core is asked by name for that opening and keeps running if it
   * refuses (Save as, a transition, another opening): the restart then throws with the reason. It does not
   * refuse for unfinished jobs, but cancels them: the UI asks the user before it calls this. When
   * `expected` is not the opening the core announced, the shell refuses before asking. Without `expected`
   * (a recovery restart from the core gate, where no project is shown) the core is asked for the opening it
   * announced. A core that is not ready (failed, stopped or still starting) is stopped without asking.
   *
   * It runs through the shutdown coordinator (`coordinate`), one attempt at a time with updates and quits.
   */
  restart(expected?: string): Promise<CoreStatus> {
    return this.coordinate("restart", () => this.restartNow(expected));
  }

  private async restartNow(expected: string | undefined): Promise<CoreStatus> {
    this.cancelAutoRestart();
    await this.pending?.catch(() => undefined);
    if (this.current.state === "ready") {
      if (expected !== undefined && expected !== this.opening) {
        this.lastRefusal = "stale";
        console.info("[shell] core: restart refused, asked for another opening than the one open");
        throw new Error(`The core did not restart. ${shutdownRefusalMessage("stale", "restart")}`);
      }
      const named = expected ?? this.opening;
      const outcome = await this.stopNow("restarting", { ...(named !== undefined && { expected: named }), keepOnRefusal: true });
      if (outcome === "refused") {
        throw new Error(`The core did not restart. ${shutdownRefusalMessage(this.lastRefusal, "restart")}`);
      }
    } else {
      await this.stopNow("restarting", {});
    }
    this.crashes = [];
    return this.start();
  }

  /** The tail of the shutdown attempts asked for: each waits for the one before it. */
  private shutdowns: Promise<unknown> = Promise.resolve();
  /** How many shutdown attempts are asked for and not settled yet, for the log. */
  private shutdownsWaiting = 0;

  /**
   * The shutdown coordinator: a restart, an update and a quit that may be refused all
   * run here, one at a time in the order asked. An attempt starts once the one before it has settled, so it
   * sees the core that one left (a restarted core, or none), never shares its reply, and never takes its
   * clean exit for its own. Process recovery (`stop` without `keepOnRefusal`) does not wait.
   */
  private coordinate<T>(kind: ShutdownKind, attempt: () => Promise<T>): Promise<T> {
    if (this.shutdownsWaiting > 0) console.info(`[shell] core: ${kind} waits for the shutdown asked before it`);
    this.shutdownsWaiting += 1;
    const run = this.shutdowns.then(attempt, attempt).finally(() => (this.shutdownsWaiting -= 1));
    this.shutdowns = run.catch(() => undefined);
    return run;
  }

  /**
   * Stops the core and waits for the process to exit. A ready core is first asked to shut down
   * gracefully (`shutdown` on its control pipe): it cancels queued and running jobs through
   * the normal cancel path, so their runs are recorded as cancelled, and cleans up. If it has not
   * exited within `gracefulStopMs` it is killed, like a core that is still starting, which
   * is killed at once. A `start()` still waiting for the core resolves right away.
   *
   * `options.expected` names the opening the quit was confirmed for. With `keepOnRefusal`, a core that
   * refuses (another opening is open, Save as copies, a project opens or closes) keeps running and the
   * outcome is `refused`; `lastRefusal` says why.
   */
  stop(message = "stopped", options: StopOptions = {}): Promise<StopOutcome> {
    // A shutdown that may be refused (a quit) goes through the coordinator; one that stops regardless
    // (process recovery) does not wait.
    return options.keepOnRefusal ? this.coordinate("quit", async () => {
      const expected = await this.openingNow(options.expected);
      return this.stopNow(message, { ...options, ...(expected !== undefined && { expected }) });
    }) : this.stopNow(message, options);
  }

  private async stopNow(message: string, options: StopOptions): Promise<StopOutcome> {
    this.cancelAutoRestart();
    const child = this.child;
    const ready = this.current.state === "ready";
    this.lastRefusal = null;
    if (child && ready && options.keepOnRefusal) {
      this.stopping = child;
      const answer = await this.askToShutDown(child, options.expected, true).finally(() => (this.stopping = null));
      if (answer === "refused") return "refused";
      this.child = null;
      this.savingFor = null;
      if (answer === "late") await terminate(child, this.options.stopTimeoutMs ?? 5_000);
      if (this.current.state !== "stopped") this.set({ state: "stopped", endpoint: null, message });
      return answer === "exited" ? "graceful" : "killed";
    }
    this.child = null;
    this.savingFor = null;
    this.abortLaunch?.(message);
    let outcome: StopOutcome = "none";
    if (child) {
      outcome = ready && (await this.askToShutDown(child, options.expected, false)) === "exited" ? "graceful" : "killed";
      if (outcome === "killed") await terminate(child, this.options.stopTimeoutMs ?? 5_000);
    }
    if (this.current.state !== "stopped") this.set({ state: "stopped", endpoint: null, message });
    return outcome;
  }

  /** Why the core refused the last shutdown `stop()` or `stopForUpdate()` asked for (`shutdown-busy`). */
  lastRefusal: string | null = null;

  /**
   * Sends `shutdown [opening]` and waits up to `gracefulStopMs` for the exit. With `listen`, a
   * `shutdown-busy` answer ends the wait (`refused`) and the control pipe stays open for a later quit.
   */
  private async askToShutDown(child: ChildProcess, expected: string | undefined, listen: boolean): Promise<"exited" | "late" | "refused"> {
    const input = child.stdin;
    if (!input || input.destroyed || child.exitCode !== null || child.signalCode !== null) {
      child.stdin?.end();
      return child.exitCode !== null || child.signalCode !== null ? "exited" : "late";
    }
    const exited = new Promise<"exited">((resolve) => child.once("exit", () => resolve("exited")));
    let timer: NodeJS.Timeout | undefined;
    const late = new Promise<"late">((resolve) => {
      timer = setTimeout(() => resolve("late"), this.options.gracefulStopMs ?? QUIT_GRACE_MS);
    });
    const refused = new Promise<"refused">((resolve) => {
      if (!listen) return;
      this.shutdownReply = {
        child,
        handle: (event, reason) => {
          if (event !== "shutdown-busy") return;
          this.lastRefusal = reason ?? "busy";
          resolve("refused");
        },
      };
    });
    const line = `shutdown${expected === undefined ? "" : ` ${expected}`}\n`;
    // A shutdown that may be refused keeps the pipe open for the next one; otherwise the core may stop
    // reading it (the older behaviour, kept for process recovery).
    if (listen) input.write(line);
    else input.end(line);
    try {
      return await Promise.race([exited, late, refused]);
    } finally {
      clearTimeout(timer);
      if (this.shutdownReply?.child === child) this.shutdownReply = null;
    }
  }

  /**
   * Gives the core an atomic idle check and waits for its graceful exit without a forced kill. The
   * check names the opening the update was confirmed for (`expected`, default the announced one); a
   * refusal names its real reason (jobs, Save as, another opening, a transition). It runs through the
   * shutdown coordinator (`coordinate`): after a restart asked before it, it asks the restarted core.
   */
  stopForUpdate(expected: string | undefined = this.opening): Promise<void> {
    return this.coordinate("update", async () => this.stopForUpdateNow(await this.openingNow(expected)));
  }

  private async stopForUpdateNow(expected: string | undefined): Promise<void> {
    const child = this.child;
    if (this.current.state !== "ready" || !child?.stdin || this.updating) {
      throw new Error("The core must be ready before installing an update.");
    }
    const input = child.stdin;
    await new Promise<void>((resolve, reject) => {
      let accepted = false;
      const finish = (error?: Error): void => {
        if (this.updating !== child) return;
        this.updating = null;
        if (this.shutdownReply?.child === child) this.shutdownReply = null;
        clearTimeout(timer);
        child.off("close", onClose);
        if (error) reject(error);
        else resolve();
      };
      const onLine = (event: string, reason: string | null): void => {
        if (event === "shutdown-accepted") accepted = true;
        if (event === "shutdown-busy") {
          this.lastRefusal = reason ?? "busy";
          finish(new Error(shutdownRefusalMessage(reason, true)));
        }
      };
      const onClose = (code: number | null): void => {
        if (this.child !== child) {
          finish(new Error("The core was stopped before the update could be installed."));
          return;
        }
        this.child = null;
        if (accepted && code === 0) {
          this.set({ state: "stopped", endpoint: null, message: "Restarting for an update." });
          finish();
        } else {
          this.crashed("The core exited without confirming a clean shutdown for the update.", { kind: "update-shutdown", code });
          finish(new Error("The core did not shut down cleanly. Try again after it restarts."));
        }
      };
      const timer = setTimeout(() => finish(new Error("The core did not shut down in time.")), 15_000);
      this.updating = child;
      this.shutdownReply = { child, handle: onLine };
      child.once("close", onClose);
      this.lastRefusal = null;
      input.write(`shutdown-if-idle${expected === undefined ? "" : ` ${expected}`}\n`, (error) => {
        if (error) finish(new Error("Could not ask the core to shut down."));
      });
    });
  }

  /**
   * The name `expected` has in the core running now. A quit or an update asked while a restart runs waits
   * for it, and the restarted core opens the same project under a new opening: the old name would be refused.
   * Only the opening the ended core had open last is translated, so one the user confirmed before another project
   * was opened is still refused.
   */
  private async openingNow(expected: string | undefined): Promise<string | undefined> {
    if (expected === undefined) return undefined;
    if (this.options.untitled && this.current.state === "ready" && this.opening === undefined) {
      // The announcement follows the ready line: a shutdown that waited for the restart can be ahead of it.
      await new Promise<void>((resolve) => {
        const done = (): void => {
          clearTimeout(timer);
          off();
          resolve();
        };
        const timer = setTimeout(done, ANNOUNCE_WAIT_MS);
        const off = this.onProject(done);
      });
    }
    let opening = expected;
    for (let next = this.reopenedAs.get(opening); next !== undefined; next = this.reopenedAs.get(opening)) opening = next;
    if (opening !== expected) console.info(`[shell] core: the shutdown asked for opening ${expected} names ${opening} after a restart`);
    return opening;
  }

  private cancelAutoRestart(): void {
    if (this.restartTimer) clearTimeout(this.restartTimer);
    this.restartTimer = null;
  }

  /** The core died after it was ready: report it, then restart unless it keeps crashing. */
  private crashed(message: string, failure: CoreFailure): void {
    this.failure = failure;
    this.set({ state: "failed", endpoint: null, message });
    const now = Date.now();
    const windowMs = this.options.restartWindowMs ?? 60_000;
    this.crashes = [...this.crashes.filter((t) => now - t < windowMs), now];
    const max = this.options.maxRestarts ?? 3;
    if (this.crashes.length > max) {
      this.failure = { kind: "too-many-crashes", code: this.crashes.length };
      this.set({ state: "failed", endpoint: null, message: `${message}\nthe core crashed ${this.crashes.length} times; not restarting` });
      return;
    }
    // Back off a little more after each crash in the window.
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null;
      void this.start();
    }, 250 * this.crashes.length);
  }

  private set(status: CoreStatus): void {
    this.current = status;
    for (const listener of this.listeners) listener(status);
  }

  private launch(): Promise<CoreStatus> {
    const token = randomBytes(24).toString("base64url");
    const args = [...(this.options.pythonArgs ?? []), "-m", "komadirector", "serve", "--port", "0"];
    args.push("--shell-stdin"); // `stop()` asks for a graceful shutdown on stdin
    if (this.options.updateShutdown) args.push("--update-shutdown");
    if (this.options.untitled) {
      args.push("--announce-project");
      // A restart keeps what the user had open: the project, or none.
      if (this.openFolder === undefined) args.push("--untitled");
      else if (this.openFolder !== null) args.push("--untitled", "--reopen", this.openFolder);
    }
    for (const origin of this.options.allowOrigins ?? []) args.push("--allow-origin", origin);
    this.set({ state: "starting", endpoint: null, message: null });
    const child = spawn(this.options.python, args, {
      cwd: this.options.cwd,
      env: { ...process.env, ...this.options.env, KOMADIRECTOR_TOKEN: token },
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true, // never open a console window
    });
    this.child = child;
    this.savingFor = null;
    this.firstOpening = undefined;
    this.announcedOpening = undefined; // the new core announces its own opening; the folder is only a hint
    // The write callback reports lifecycle errors. Prevent a broken pipe from crashing the shell.
    child.stdin?.on("error", () => {});
    const stderr: string[] = [];
    child.stderr?.on("data", (chunk: Buffer) => {
      stderr.push(chunk.toString());
      if (stderr.length > 200) stderr.shift();
    });

    return new Promise<CoreStatus>((resolve) => {
      const settle = (status: CoreStatus): void => {
        clearTimeout(timer);
        if (this.abortLaunch === abort) this.abortLaunch = null;
        resolve(status);
      };
      const abort = (message: string): void => settle({ state: "stopped", endpoint: null, message });
      this.abortLaunch = abort;
      const fail = (message: string, failure: CoreFailure): void => {
        if (this.child === child) {
          this.child = null;
          child.kill();
          this.failure = failure;
          this.set({ state: "failed", endpoint: null, message });
        }
        settle(this.current);
      };
      const timer = setTimeout(
        () => fail(`the core did not start in time\n${stderr.join("")}`, { kind: "start-timeout", code: null }),
        this.options.timeoutMs ?? 30_000,
      );
      child.once("error", (e: NodeJS.ErrnoException) =>
        fail(`could not start the core (${this.options.python}): ${e.message}`, { kind: "spawn-error", code: e.code ?? null }),
      );
      let ready = false;
      child.once(this.options.updateShutdown ? "close" : "exit", (code, signal) => {
        if (this.child !== child || this.stopping === child) return; // stopped on purpose
        if (this.updating === child) return; // the update's close handler also drains the acknowledgement line
        const message = `the core exited (${code ?? signal})\n${stderr.join("")}`.trim();
        if (!ready) return fail(message, { kind: "exit-before-ready", code: code ?? signal });
        this.child = null;
        this.crashed(message, { kind: "crash", code: code ?? signal });
      });
      createInterface({ input: child.stdout! }).on("line", (line) => {
        let message: { event?: unknown; port?: unknown; folder?: unknown; active?: unknown; opening?: unknown; reason?: unknown };
        try {
          message = JSON.parse(line) as typeof message;
        } catch {
          return;
        }
        if (typeof message.event === "string") {
          const reason = typeof message.reason === "string" ? message.reason : null;
          if (this.shutdownReply?.child === child) this.shutdownReply.handle(message.event, reason);
        }
        const opening = typeof message.opening === "string" ? message.opening : undefined;
        if (message.event === "project" && this.child === child && (message.folder === null || typeof message.folder === "string")) {
          this.openFolder = message.folder;
          this.announcedOpening = opening;
          if (this.firstOpening === undefined && opening !== undefined) {
            this.firstOpening = opening;
            const last = this.lastAnnounced;
            // Only the project the last core had open at its end, opened again: any other opening stays stale.
            if (last?.opening !== undefined && last.opening !== opening && last.folder !== null && last.folder === message.folder) {
              this.reopenedAs.set(last.opening, opening);
            }
          }
          this.lastAnnounced = { opening, folder: message.folder };
          for (const listener of this.projectListeners) listener({ opening, folder: message.folder });
        }
        if (message.event === "saving" && this.child === child && typeof message.active === "boolean") {
          // A Save as belongs to the opening it copies; an end names it too (older cores name none).
          if (message.active) this.savingFor = opening ?? this.announcedOpening ?? null;
          else if (opening === undefined || opening === this.savingFor) this.savingFor = null;
        }
        if (message.event === "ready" && typeof message.port === "number" && this.child === child) {
          const endpoint = { baseUrl: `http://127.0.0.1:${message.port}`, token };
          void (async () => {
            await this.options.onReady?.(endpoint).catch(() => undefined);
            // Stopped, failed or timed out meanwhile: that path already settled the launch.
            if (this.child !== child) return;
            ready = true;
            this.set({ state: "ready", endpoint, message: null });
            settle(this.current);
          })();
        }
      });
    });
  }
}
