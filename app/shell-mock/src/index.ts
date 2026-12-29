/**
 * Browser implementation of the shell contract, for running the UI in a plain browser
 * (development and Playwright tests). It has no native features: dialogs, file drop, menus and
 * the core's lifecycle are played by the developer or the test through the {@link MockDriver}.
 */
import {
  type AppInfo,
  type BridgeResult,
  type CommandArgs,
  type CommandHandlers,
  type CoreEndpoint,
  type CoreStatus,
  type EventName,
  type EventPayload,
  type Json,
  MENU_DISABLED_AT_START,
  MenuCommand,
  type SecretName,
  SecretsHandOver,
  type ShellBridge,
  ShellError,
  type Theme,
  type UpdateStatus,
  dispatch,
  secretsStatus,
} from "@komadirector/shell-contract";

/** Starts and stops a core for the mock, since a browser cannot launch processes. */
export interface MockCore {
  start(): Promise<CoreEndpoint>;
  stop(): Promise<void>;
}

export interface MockShellOptions {
  appInfo?: Partial<Omit<AppInfo, "shell">>;
  /** A running core's endpoint, or a launcher. Without one the core reads as stopped. */
  core?: CoreEndpoint | MockCore;
  update?: UpdateStatus;
  /** Whether `secrets.set` works (default true); false plays a computer without encrypted storage. */
  secretsAvailable?: boolean;
}

/** Plays the user and the OS for a mock shell. */
export interface MockDriver {
  emit<K extends EventName>(event: K, payload: EventPayload<K>): void;
  /** The next open dialog answers with these paths (`null`: cancelled). Default: cancelled. A promise keeps it up until then. */
  stubOpenDialog(paths: string[] | null | Promise<string[] | null>): void;
  stubSaveDialog(path: string | null): void;
  /**
   * The next `secrets.status` not stubbed yet waits for `stored` and names those secrets as set, or fails with its
   * error, as a shell whose file is held. Changes nothing that is stored.
   */
  stubSecretsStatus(stored: Promise<SecretName[]>): void;
  dropFiles(paths: string[]): void;
  /** `opening`: the project opening the click names, as the Electron shell sends it; left out, it names none. */
  clickMenu(command: MenuCommand, opening?: string): void;
  /**
   * The user closes the window or quits, as the Electron shell reports it (`window.closing`): answers with what the
   * UI sends back. A browser has no such moment of its own, and nothing closes. `saved`: Save as in the shell's
   * question has just saved the untitled project.
   */
  closeWindow(saved?: boolean): Promise<CommandArgs<"window.closeAnswer">>;
  /** What the UI answered to each close it asked for itself (`window.close`), in order. */
  readonly ownCloses: readonly CommandArgs<"window.closeAnswer">[];
  /** The menu commands whose items would show disabled now (`menu.setDisabled`). */
  readonly disabledMenu: readonly MenuCommand[];
  readonly title: string;
  readonly theme: Theme;
  readonly revealed: readonly string[];
  /** Paths handed to their default app (`path.open`; `log.openFolder` adds `MOCK_LOG_FOLDER`). */
  readonly opened: readonly string[];
  /** Records the UI wrote with `log.write`, as `LEVEL event (command, reason, error): message`. */
  readonly logLines: readonly string[];
}

/** The log folder the mock shell "opens" (`log.openFolder`): it has none. */
export const MOCK_LOG_FOLDER = "/mock/logs";

export interface MockShell {
  bridge: ShellBridge;
  driver: MockDriver;
}

/**
 * A shell for the browser and tests that answers the shell contract from memory. Its core launcher knows no
 * project, so `core.restart` does not compare the opening it names.
 */
export function createMockShell(options: MockShellOptions = {}): MockShell {
  const appInfo: AppInfo = { name: "KomaDirector", version: "0.0.0-mock", platform: "browser", ...options.appInfo, shell: "mock" };
  const listeners = new Map<string, Set<(payload: Json) => void>>();
  let openAnswer: string[] | null | Promise<string[] | null> = null;
  let saveAnswer: string | null = null;
  const secretsAnswers: Promise<SecretName[]>[] = [];
  let title = "KomaDirector";
  let disabledMenu: readonly MenuCommand[] = MENU_DISABLED_AT_START;
  let theme: Theme = "system";
  const revealed: string[] = [];
  const opened: string[] = [];
  const logLines: string[] = [];
  /** The closes the test waits for, by their number (`closeWindow`). */
  const closeAnswers = new Map<number, (answer: CommandArgs<"window.closeAnswer">) => void>();
  let closeRequests = 0;
  const ownCloses: CommandArgs<"window.closeAnswer">[] = [];
  /** Asks the UI whether the window may close, like the Electron shell. */
  const askToClose = (saved?: boolean): Promise<CommandArgs<"window.closeAnswer">> => new Promise((resolve) => {
    closeRequests += 1;
    closeAnswers.set(closeRequests, resolve);
    emit("window.closing", { request: closeRequests, ...(saved && { saved }) });
  });
  // Secrets live in memory only and are handed to the core like a native shell does.
  const secretValues = new Map<SecretName, string>();
  const secretsAvailable = options.secretsAvailable ?? true;
  const handOver = new SecretsHandOver(() => Object.fromEntries(secretValues));
  const secrets = () => secretsStatus(secretsAvailable, secretValues.keys());
  async function syncSecrets(): Promise<void> {
    try {
      await handOver.sync();
    } catch (e) {
      throw new ShellError("Failed", `Saved, but ${e instanceof Error ? e.message : "the hand-over failed"}.`);
    }
  }

  function emit(event: string, payload: unknown): void {
    const copy = JSON.parse(JSON.stringify(payload)) as Json;
    for (const handler of listeners.get(event) ?? []) handler(copy);
  }

  const launcher: MockCore | null =
    options.core && "start" in options.core ? options.core : null;
  let core: CoreStatus = options.core && !launcher
    ? { state: "ready", endpoint: options.core as CoreEndpoint, message: null }
    : { state: "stopped", endpoint: null, message: "no core configured for the mock shell" };
  if (core.endpoint) void handOver.coreReady(core.endpoint);
  const setCore = (status: CoreStatus): void => {
    core = status;
    if (status.state !== "ready") handOver.coreGone();
    emit("core.status", status);
  };
  async function startCore(): Promise<CoreStatus> {
    if (!launcher) throw new ShellError("NotSupported", "the mock shell has no core launcher");
    setCore({ state: "starting", endpoint: null, message: null });
    try {
      const endpoint = await launcher.start();
      await handOver.coreReady(endpoint);
      setCore({ state: "ready", endpoint, message: null });
    } catch (e) {
      setCore({ state: "failed", endpoint: null, message: e instanceof Error ? e.message : String(e) });
    }
    return core;
  }
  const started = launcher ? startCore() : Promise.resolve(core);

  const update = options.update ?? { state: "unsupported", version: null, message: null };
  const handlers: CommandHandlers = {
    "app.info": () => ({ ...appInfo }),
    "core.status": () => core,
    // The mock's launcher knows no project, so the opening a restart names is not compared.
    "core.restart": async () => {
      await started;
      if (!launcher) throw new ShellError("NotSupported", "the mock shell has no core launcher");
      await launcher.stop();
      setCore({ state: "stopped", endpoint: null, message: "restarting" });
      return startCore();
    },
    "dialog.open": async () => {
      const answer = openAnswer;
      openAnswer = null;
      return { paths: (await answer) ?? [] };
    },
    "dialog.save": () => {
      const path = saveAnswer;
      saveAnswer = null;
      return { path };
    },
    "path.reveal": ({ path }) => {
      revealed.push(path);
      return null;
    },
    "path.open": ({ path }) => {
      opened.push(path);
      return null;
    },
    "window.setTitle": ({ title: t }) => {
      title = t;
      if (typeof document !== "undefined") document.title = t;
      return null;
    },
    // A browser closes its own window: only `driver.closeWindow` waits for an answer.
    "window.closeAnswer": (answer) => {
      closeAnswers.get(answer.request)?.(answer);
      closeAnswers.delete(answer.request);
      return null;
    },
    "window.close": () => {
      void askToClose().then((answer) => ownCloses.push(answer));
      return null;
    },
    // The mock has no menu; tests read what one would show.
    "menu.setDisabled": ({ commands }) => {
      disabledMenu = MenuCommand.options.filter((command) => commands.includes(command));
      return null;
    },
    "window.setTheme": ({ theme: next }) => {
      theme = next;
      return null;
    },
    "update.status": () => update,
    "update.check": () => update,
    "update.download": () => {
      if (update.state !== "downloaded") throw new ShellError("NotSupported", "the mock shell cannot download updates");
      return update;
    },
    "update.apply": ({ hasUnsavedChanges }) => {
      if (update.state !== "downloaded") throw new ShellError("NotSupported", "no downloaded update");
      if (hasUnsavedChanges) throw new ShellError("Failed", "Save or discard project changes before restarting.");
      return null;
    },
    "secrets.status": async () => {
      const answer = secretsAnswers.shift();
      return answer ? secretsStatus(secretsAvailable, await answer) : secrets();
    },
    "secrets.set": async ({ name, value }) => {
      if (!secretsAvailable) throw new ShellError("NotSupported", "The mock shell plays a computer without encrypted storage.");
      secretValues.set(name, value.trim());
      await syncSecrets();
      return secrets();
    },
    "secrets.clear": async ({ name }) => {
      secretValues.delete(name);
      await syncSecrets();
      return secrets();
    },
    // A browser has no log folder: lines stay in memory for tests (`driver.logLines`).
    "log.write": ({ level, event, command, reason, error, message }) => {
      const fields = [command, reason, error].filter((field) => field !== undefined);
      logLines.push(`${level.toUpperCase()} ${event}${fields.length > 0 ? ` (${fields.join(", ")})` : ""}${message ? `: ${message}` : ""}`);
      if (logLines.length > 1000) logLines.shift();
      return null;
    },
    // A browser has no log file of its own, so nothing raw is ever written here.
    "log.mode": () => ({ diagnostic: false }),
    "log.openFolder": () => {
      opened.push(MOCK_LOG_FOLDER);
      return null;
    },
  };

  const bridge: ShellBridge = {
    kind: "mock",
    invoke: (command: string, args: Json): Promise<BridgeResult> => dispatch(handlers, command, args),
    listen(event, handler) {
      let set = listeners.get(event);
      if (!set) listeners.set(event, (set = new Set()));
      set.add(handler);
      return () => {
        set.delete(handler);
      };
    },
  };

  const driver: MockDriver = {
    emit,
    stubOpenDialog: (paths) => (openAnswer = paths),
    stubSaveDialog: (path) => (saveAnswer = path),
    stubSecretsStatus: (stored) => void secretsAnswers.push(stored),
    dropFiles: (paths) => emit("file.drop", { paths }),
    clickMenu: (command, opening) => emit("menu.command", { command, ...(opening !== undefined && { opening }) }),
    closeWindow: askToClose,
    get ownCloses() {
      return ownCloses;
    },
    get disabledMenu() {
      return disabledMenu;
    },
    get title() {
      return title;
    },
    get theme() {
      return theme;
    },
    get revealed() {
      return revealed;
    },
    get opened() {
      return opened;
    },
    get logLines() {
      return logLines;
    },
  };
  return { bridge, driver };
}
