// Electron main process: one window with the security defaults from app/AGENTS.md (rule 4),
// the contract's commands over one IPC channel, the application menu and the core sidecar.
//
// The UI is served from the custom scheme komadirector://ui (not file://), so it has a real origin
// that the core's CORS and WebSocket checks can allow (rule 8). The core is launched with that origin.
//
// Environment:
//   KOMADIRECTOR_UI_URL      load the UI from this URL (the Vite dev server) instead of ui/dist
//   KOMADIRECTOR_CORE_PYTHON the core's Python (default: core/.venv of this checkout)
//   KOMADIRECTOR_CORE_BUNDLE start this built core bundle instead (core/packaging/build-bundle.ps1);
//                          a packaged app always starts the bundle in its resources (`core/`)
//   KOMADIRECTOR_TEST=1      test mode: the window never takes focus and stays off screen
//   KOMADIRECTOR_USER_DATA_DIR  test mode of an unpackaged app only, absolute path: Electron's user data folder (default %APPDATA%\@komadirector\shell-electron
//                          and its macOS/Linux equivalents), so tests never share or touch the user's profile
//   KOMADIRECTOR_LOG_LEVEL   debug | info | warning | error for the shell's and the core's logs (default: the
//                          `logging.level` app setting, else info). Logs go to <user data>/logs (docs/logging.md)
// First dependency: configure both profile paths before any shell module can use them.
import "./startup-profile.ts";
import { PROJECT_WARNING_HEADER } from "@komadirector/core-client";
import {
  type CommandArgs,
  type EventName,
  type EventPayload,
  IPC_EVENT,
  IPC_INVOKE,
  MENU_DISABLED_AT_START,
  type RenderedProject,
  SecretName,
  SecretsHandOver,
  UPDATE_CHECK_ON_LAUNCH,
  dispatch,
} from "@komadirector/shell-contract";
import { BrowserWindow, Menu, app, dialog, ipcMain, nativeTheme, net, powerMonitor, protocol } from "electron";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createHandlers } from "./commands.ts";
import { CoreProcess, chooseCore, shutdownRefusalMessage } from "./core.ts";
import { safeStorageEncryptor } from "./electron-secrets.ts";
import { electronUpdates } from "./electron-updates.ts";
import { DiagnosticMode, readStoredSetting } from "./diagnostic.ts";
import { FileLogger, RendererBudget, consoleSource, parseLevel, writeRendererRecord } from "./log.ts";
import { buildMenu, setMenuDisabled } from "./menu.ts";
import { childText, registerEnvSecrets, registerSecret } from "./redact.ts";
import { packagedRenderEnv } from "./render-runtime.ts";
import { SECRETS_FILE, SecretStore } from "./secrets.ts";
import { readInitialSetting, readInitialTheme, settingsPath, windowBackground } from "./theme.ts";
import { UI_CSP, UI_HOST, resolveUiFile } from "./ui-protocol.ts";
import { Updates } from "./updates.ts";

const UI_DIST = path.resolve(__dirname, "../../ui/dist");
const CORE_DIR = path.resolve(__dirname, "../../../core");
const UI_SCHEME = "komadirector";
const UI_ORIGIN = `${UI_SCHEME}://${UI_HOST}`;
const DEV_URL = process.env.KOMADIRECTOR_UI_URL;
const TEST = process.env.KOMADIRECTOR_TEST === "1";

if (TEST) {
  // Keep rendering while the window is off screen or covered (off-screen test mode).
  app.commandLine.appendSwitch("disable-features", "CalculateNativeWinOcclusion");
  app.commandLine.appendSwitch("disable-renderer-backgrounding");
  app.commandLine.appendSwitch("disable-background-timer-throttling");
}

protocol.registerSchemesAsPrivileged([
  { scheme: UI_SCHEME, privileges: { standard: true, secure: true, supportFetchAPI: true } },
]);

// The app log (docs/logging.md): shell-<time>-<pid>.log here, and the core writes its own
// core-<time>-<pid>.log in the same folder.
const LOG_DIR = path.join(app.getPath("userData"), "logs");
const logger = new FileLogger({
  dir: LOG_DIR,
  level: parseLevel(process.env.KOMADIRECTOR_LOG_LEVEL) ?? parseLevel(readInitialSetting("logging.level")) ?? "info",
  echo: !app.isPackaged && !TEST,
});
const log = logger.for("main");
// Secret values are registered for redaction before anything could log them.
registerEnvSecrets(process.env, SecretName.options);
log.info(`KomaDirector ${app.getVersion()} starting (Electron ${process.versions.electron}, ${process.platform}, ${app.isPackaged ? "packaged" : "development"}), log file ${path.basename(logger.file)}`);

/**
 * Diagnostic mode (diagnostic.ts, docs/logging.md): raw text from outside the shell's own code
 * (renderer free text and console messages, the core's error output) is logged only while it is on.
 * KOMADIRECTOR_LOG_DIAGNOSTIC wins; else the `logging.diagnostic` app setting, which the core stores.
 * The setting is read again every two seconds (a change made elsewhere) and at once on `log.mode`,
 * which the UI calls after changing it.
 */
const DIAGNOSTIC_SETTING = "logging.diagnostic";
const diagnosticMode = new DiagnosticMode({
  env: process.env.KOMADIRECTOR_LOG_DIAGNOSTIC,
  initial: readInitialSetting(DIAGNOSTIC_SETTING),
  read: () => readStoredSetting(DIAGNOSTIC_SETTING, settingsPath()),
  onChange: (on) => log.info(`diagnostic mode ${on ? "on" : "off"} (setting)`),
});
{
  // The timer's reads never pile up: one at a time (`log.mode` reads on its own).
  let polling = false;
  setInterval(() => {
    if (polling) return;
    polling = true;
    void diagnosticMode.refresh().finally(() => {
      polling = false;
    });
  }, 2_000).unref();
}
function diagnostic(): boolean {
  return diagnosticMode.on;
}

// What the renderer may log, through log.write and its console together (the least trusted writer).
const rendererBudget = new RendererBudget();
/** Charges one renderer line of `bytes` (exactly what the file gets for it) to `sender`'s budget. */
function rendererMayLog(sender: number, bytes: number): boolean {
  if (rendererBudget.take(sender, bytes)) {
    const dropped = rendererBudget.takeDropped();
    if (dropped) log.warning(`${dropped} renderer records dropped (over the log budget)`);
    return true;
  }
  return false;
}

let mainWindow: BrowserWindow | null = null;
const updater = electronUpdates(TEST);
// Secrets: encrypted in the user data folder, handed to every core before it is reported
// ready and after every change, over the authenticated local API (never on its command line).
const secretStore = new SecretStore(path.join(app.getPath("userData"), SECRETS_FILE), safeStorageEncryptor);
const secretsHandOver = new SecretsHandOver(async () => {
  const values = await secretStore.values();
  for (const value of Object.values(values)) registerSecret(value);
  return values;
});
const core = new CoreProcess({
  ...chooseCore(CORE_DIR, app.isPackaged ? path.join(process.resourcesPath, "core") : null),
  updateShutdown: updater !== null,
  untitled: true,
  env: {
    KOMADIRECTOR_LOG_DIR: LOG_DIR,
    // A packaged app runs render.webcodecs with its own executable (render-runtime.ts).
    ...(app.isPackaged ? packagedRenderEnv(process.execPath, process.resourcesPath) : {}),
  },
  allowOrigins: [UI_ORIGIN, ...(DEV_URL ? [new URL(DEV_URL).origin] : [])],
  onReady: (endpoint) => secretsHandOver.coreReady(endpoint),
});
// The shell follows the core's opening (docs/design/project-opening.md): every announcement replaces it,
// and a quit or the close prompt names the opening the user confirmed. Opening ids are random tokens,
// not secrets; the folder is logged only in diagnostic mode.
core.onProject(({ opening, folder }) => {
  log.info(`core announced project opening ${opening ?? "unknown"}${diagnostic() && folder ? ` (${folder})` : ""}`);
});

function send<K extends EventName>(event: K, payload: EventPayload<K>): void {
  if (mainWindow && !mainWindow.isDestroyed() && !mainWindow.webContents.isDestroyed()) {
    mainWindow.webContents.send(IPC_EVENT, event, payload);
  }
}

/**
 * Serves ui/dist under komadirector://ui/: regular files inside the folder only (`resolveUiFile`),
 * each with the UI's Content-Security-Policy.
 */
function serveUi(): void {
  protocol.handle(UI_SCHEME, async (request) => {
    const file = resolveUiFile(UI_DIST, request.url);
    if (!file) return new Response("not found", { status: 404, headers: { "Content-Security-Policy": UI_CSP } });
    const response = await net.fetch(pathToFileURL(file).toString());
    const headers = new Headers(response.headers);
    headers.set("Content-Security-Policy", UI_CSP);
    headers.set("X-Content-Type-Options", "nosniff");
    return new Response(response.body, { status: response.status, headers });
  });
}

function watchCsp(win: BrowserWindow): void {
  win.webContents.on("console-message", (event) => {
    // Refused eval surfaces as an EvalError (for example logged by React), not as a CSP message.
    if (/Content Security Policy|EvalError/i.test(event.message)) cspViolations.push(event.message);
  });
}

function createWindow(): BrowserWindow {
  const win = new BrowserWindow({
    width: 1400,
    height: 900,
    title: "KomaDirector",
    // Packaged windows use the platform icon embedded by electron-builder.
    ...(!app.isPackaged && {
      icon: path.join(__dirname, "../installer", process.platform === "win32" ? "icon.ico" : "window.png"),
    }),
    backgroundColor: windowBackground(nativeTheme.shouldUseDarkColors),
    show: false,
    ...(TEST && { x: -20000, y: -20000, focusable: false, skipTaskbar: true }),
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  // Tests: show without activating, or Chromium treats the page as hidden and stops rendering.
  if (TEST) win.showInactive();
  else win.once("ready-to-show", () => win.show());
  // The title belongs to the shell contract (window.setTitle), not to the page's <title>.
  win.on("page-title-updated", (event) => event.preventDefault());
  // The UI never opens other windows or navigates away from itself.
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.webContents.on("will-navigate", (event) => event.preventDefault());
  // A page that loads (first load, reload, after a crash) has not said yet which items are available: the
  // menu goes back to its start state until it does, instead of keeping the last page's.
  win.webContents.on("did-start-navigation", (details) => {
    if (details.isMainFrame && !details.isSameDocument) setMenuDisabled(Menu.getApplicationMenu(), MENU_DISABLED_AT_START);
  });
  // Persistent project data and app settings live in the core, so a reload after a renderer crash
  // keeps saved work while dropping renderer-only UI state (scroll positions, selection, stars,
  // drafts, session export state).
  win.webContents.on("render-process-gone", (_event, details) => {
    log.warning(`the window's renderer process is gone (${details.reason}, exit code ${details.exitCode})`);
    if (details.reason !== "clean-exit") win.webContents.reload();
  });
  // Errors the page logs to its console (uncaught exceptions included) reach the log even when the
  // UI could not send them itself.
  win.webContents.on("console-message", (event) => {
    if (event.level !== "error") return;
    // Console text may quote anything the page held; where it came from is enough by default.
    const at = `${consoleSource(event.sourceId)}:${Number(event.lineNumber) || 0}`;
    const message = diagnostic() ? `${at}: ${event.message}` : `console error at ${at}`;
    // Charged the exact bytes of the formatted line; over the budget it is dropped and counted.
    logger.write("error", "renderer", "console", message, {}, (bytes) => rendererMayLog(win.webContents.id, bytes));
  });
  win.on("closed", () => {
    if (mainWindow === win) mainWindow = null;
  });
  askBeforeClosingUntitled(win);
  if (TEST) watchCsp(win);
  void win.loadURL(DEV_URL ?? `${UI_ORIGIN}/index.html`);
  return win;
}

/**
 * Closing the window while something is typed, or with an untitled project that has content: the UI
 * blocks the unload (`beforeunload`, it knows both). First the UI saves what is typed (`askPage`) and, for a
 * saved project, stops once for what is not applied and for job results that are not saved, and asks about jobs under way (it closes the window itself after the answer, `window.close`); a saved project's window then closes, and for an untitled
 * one the shell asks Save as / Don't save / Cancel, naming what is not applied. The window closes only once the
 * answer is carried out: Save as saves the project in the core, has the UI stop for what is not in the copy,
 * and then closes; Don't save closes the project in the core, which discards an untitled one, and then closes.
 * If either fails the window stays open with the error. A reload is never blocked.
 *
 * The prompt is for the project the UI shows: the UI reports its opening, folder and
 * revision with the title, and the shell asks only when that matches the opening the core announced. Save
 * as and Close name that snapshot, Don't save names the revision the user saw (the core refuses to discard
 * work added since and the shell asks again), so a project opened meanwhile (another window, a restart) is
 * never saved or discarded by it. The quit that follows names the opening left open: the snapshot's after
 * Save as or Close anyway, `none` only after a successful Don't save.
 */
function askBeforeClosingUntitled(win: BrowserWindow): void {
  let closing = false;
  let answering = false; // the prompt or its answer is under way: a second close waits for it
  let waiting = false; // the page has not said yet what it shows: a second close waits too
  let waited = false; // it did not say so in time: the next close goes on without it
  win.on("close", (event) => { // emitted before the page's beforeunload
    if (core.saving) {
      // Quitting would stop the core in the middle of the copy: the window stays open.
      event.preventDefault();
      refuseCloseWhileSaving(win);
      return;
    }
    if (rendered === undefined && core.status.state === "ready" && !waited) {
      // The page may be about to show an untitled project, which the user must be asked about.
      event.preventDefault();
      if (waiting) return;
      waiting = true;
      void pageReported().then((reported) => {
        waiting = false;
        if (win.isDestroyed()) return;
        waited = !reported;
        win.close();
      });
      return;
    }
    waited = false;
    closing = true;
    // The quit that may follow names the project on screen now, not whatever the core announces when the
    // quit is delivered. The close prompt overrides it after its answer.
    closeIntentOpening = renderedOpening();
    quitOpening = undefined;
  });
  win.webContents.on("will-prevent-unload", (event) => {
    if (!closing) {
      event.preventDefault(); // a reload: let it happen
      return;
    }
    closing = false;
    if (answering) return;
    answering = true;
    void askPage(win)
      .then(async ({ proceed, unapplied }) => {
        if (!proceed || win.isDestroyed()) return;
        // The project the quit names is the one on screen now, after the wait.
        closeIntentOpening = renderedOpening();
        if (rendered?.unsaved) {
          await closeUntitled(win, unapplied);
          return;
        }
        console.info("[shell] close: nothing on screen is left unsaved, or the user gave it up; closing the window");
        win.destroy();
      })
      .catch((error: unknown) => log.error(`close: failed (${errorType(error)})`))
      .finally(() => { answering = false; });
  });
}

/**
 * Waits until the page says which project it shows, after it loaded or the core started again: true once it
 * did, or when no core is ready any more. False after `RENDERED_CATCH_UP_MS`: a page that cannot read the project
 * must not keep the app open. Closing then loses nothing: an untitled project stays in the app data and opens again
 * at the next launch.
 */
async function pageReported(): Promise<boolean> {
  log.info("close: the page has not said yet which project it shows; waiting for it");
  const deadline = Date.now() + RENDERED_CATCH_UP_MS;
  while (rendered === undefined && core.status.state === "ready") {
    if (Date.now() >= deadline) {
      log.warning("close: the page did not say in time which project it shows; closing without it");
      return false;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  return true;
}

/** How long the shell waits for the page's answer: longer than the page waits for the core (`LEAVE_TIMEOUT_MS`). */
const CLOSE_ANSWER_MS = 10_000;
let closeRequests = 0;
/** How long a shutdown of the computer counts: another app can still call it off, and later closes ask as usual. */
const SHUTDOWN_COUNTS_MS = 60_000;
/**
 * When the system last said that it shuts down (macOS and Linux, `powerMonitor`), which quits the app like a user does.
 * Windows ends the app without a close, so nothing is asked there.
 */
let shutdownAt = Number.NEGATIVE_INFINITY;
/** Takes the page's `window.closeAnswer` while the shell waits for one. */
let pageAnswer: ((answer: CommandArgs<"window.closeAnswer">) => void) | undefined;

/**
 * Has the page save what is being typed before the window closes: `proceed` when it may close, `unapplied`
 * naming what is only on screen. The page says itself why it stays open. `saved`: Save as has just saved the
 * untitled project, and the page stops for what is not in the copy. A page that does not answer in time (it hangs)
 * cannot save anything any more, so the user decides here instead: closing is never blocked for good.
 */
async function askPage(win: BrowserWindow, saved = false): Promise<{ proceed: boolean; unapplied: string[] }> {
  const request = (closeRequests += 1);
  let timer: NodeJS.Timeout | undefined;
  const answer = await new Promise<CommandArgs<"window.closeAnswer"> | undefined>((resolve) => {
    timer = setTimeout(() => resolve(undefined), CLOSE_ANSWER_MS);
    pageAnswer = (given) => {
      if (given.request === request) resolve(given); // a late answer to an earlier close decides nothing
    };
    const shutdown = Date.now() - shutdownAt < SHUTDOWN_COUNTS_MS;
    send("window.closing", { request, ...(saved && { saved }), ...(shutdown && { shutdown }) });
  }).finally(() => {
    clearTimeout(timer);
    pageAnswer = undefined;
  });
  if (answer) {
    rendered = answer.project;
    if (!answer.proceed) log.info("close: the window stays open and says why: something is not saved or applied, or it asks about jobs under way");
    return { proceed: answer.proceed, unapplied: answer.unapplied ?? [] };
  }
  log.warning("close: the page did not answer in time; asking the user");
  if (win.isDestroyed()) return { proceed: false, unapplied: [] };
  const { response } = await dialog.showMessageBox(win, {
    type: "warning",
    message: "The window is not responding.",
    detail: "Text you were typing may not be saved.",
    buttons: ["Keep open", "Close anyway"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  });
  console.info(`[shell] close: the page does not answer -> ${response === 1 ? "closing anyway" : "the window stays open"}`);
  return { proceed: response === 1, unapplied: [] };
}

let refusingClose = false; // the "still saving" message is on screen: a second close shows no other
/**
 * Closing the window or quitting while Save as copies the project: the core announced
 * the copy (`CoreProcess.saving`), so the window stays open and the user is told to wait. Quitting
 * then would stop the core mid-copy; its journal would recover the project at the next
 * launch, but finishing the copy is better.
 */
function refuseCloseWhileSaving(win: BrowserWindow): void {
  log.info("close refused: Save as is still copying the project");
  if (refusingClose || win.isDestroyed()) return;
  refusingClose = true;
  void dialog
    .showMessageBox(win, {
      type: "info",
      message: "The project is still being saved.",
      detail: "Save as is copying the project to its new folder. Close the app when it has finished.",
      buttons: ["OK"],
      noLink: true,
    })
    .finally(() => { refusingClose = false; });
}

/**
 * The project the UI last reported on screen (`window.setTitle`; `null`: it shows that none is open), or undefined
 * while it is not known: before the first report, again from the moment the core stops or starts (`forgetRendered`),
 * and after a refused quit, whose new window has not reported yet.
 */
let rendered: RenderedProject | undefined;

/** An untitled project with content the close question is about: what the UI showed when it was asked. */
interface CloseSnapshot {
  opening: string;
  folder: string;
  revision: number;
}

/**
 * The snapshot the close question acts on: the project the UI shows, if it is an untitled project with
 * content of the opening the core announced. Undefined when they disagree (the UI is behind the core's
 * announcement, or ahead of it): asking then could act on a project the user is not looking at.
 */
function closeSnapshot(): CloseSnapshot | undefined {
  const shown = rendered;
  if (!shown?.unsaved || core.opening === undefined || shown.opening !== core.opening) return undefined;
  return { opening: shown.opening, folder: shown.folder, revision: shown.revision };
}

/** Asks about the untitled project on screen until the answer is carried out; `unapplied` is named in the question. */
async function closeUntitled(win: BrowserWindow, unapplied: readonly string[]): Promise<void> {
  // Captured before the question: the answer acts on this project only.
  const snapshot = closeSnapshot();
  if (snapshot === undefined) {
    log.warning("close: the project on screen is not the one the core announced; the window stays open");
    await dialog.showMessageBox(win, {
      type: "info",
      message: "The open project changed.",
      detail: "The window stays open while it shows the open project. Check the project and close again.",
      noLink: true,
    });
    return;
  }
  for (let round = 0; ; round += 1) {
    console.info("[shell] close: untitled project has content, asking Save as / Don't save / Cancel");
    const answer = await askCloseUntitled(win, snapshot, unapplied, round > 0);
    if (answer !== "ask-again") {
      if (answer === "close" && !win.isDestroyed()) {
        console.info("[shell] close: closing the window");
        win.destroy();
      }
      return;
    }
  }
}

/**
 * One round of the close question about `snapshot`. `ask-again`: Don't save was refused because the
 * project moved past the revision the user saw (a late import H1); `snapshot` now holds the
 * revision the UI shows since, and the question is asked again saying so (`changed`).
 */
async function askCloseUntitled(
  win: BrowserWindow, snapshot: CloseSnapshot, unapplied: readonly string[], changed: boolean,
): Promise<"close" | "stay" | "ask-again"> {
  const { opening } = snapshot;
  // Read before every question: Save as may cancel the jobs named here and no others.
  const jobs = (await unfinishedJobs(opening)) ?? [];
  if (win.isDestroyed()) return "stay";
  const detail = changed
    ? "The project changed since you were asked: it now shows what was added. Nothing was discarded."
    : "An untitled project lives in the app's data folder until you save it.";
  const named = unapplied.length > 0
    ? `\n\nNot applied yet, so not saved: ${unapplied.join(", ")}. Save as… does not save it either: the window then stays open, so you can apply it.`
    : "";
  const { response } = await dialog.showMessageBox(win, {
    type: "question",
    message: "Save changes to \"Untitled\" before closing?",
    detail: detail + named + closeJobsText(jobs.length),
    buttons: ["Save as…", "Don't save", "Cancel"],
    defaultId: 0,
    cancelId: 2,
    noLink: true,
  });
  if (win.isDestroyed()) return "stay";
  if (response === 2) {
    console.info("[shell] close: cancelled, the window stays open");
    return "stay";
  }
  if (core.opening !== opening) {
    // Another project was announced while the question was up: the answer was not given for it.
    log.warning("close: the open project changed while asking; the window stays open");
    await dialog.showMessageBox(win, {
      type: "info",
      message: "The open project changed.",
      detail: "The window stays open. Check the project and close again.",
      noLink: true,
    });
    return "stay";
  }
  if (response === 0) {
    if (!(await saveUntitledAs(win, snapshot, jobs))) return "stay";
    if (win.isDestroyed()) return "close";
    // The copy has neither what is not applied nor what was typed while it was made: the page names it and stays.
    if ((await askPage(win, true)).proceed) return "close";
    console.info("[shell] close: saved, but something on screen is not in the copy; the window stays open");
    quitOpening = undefined; // no quit follows
    return "stay";
  }
  return discardUntitled(win, snapshot);
}

/** The opening a quit names after the close prompt: the one its answer left open. */
let quitOpening: string | undefined;

/**
 * The opening on screen when the user closed the window (`none`: no project shown), or undefined when the UI
 * never reported one (it failed before its first title). A quit names it, so a project another client opened
 * while the UI still showed the last one is not stopped.
 */
let closeIntentOpening: string | undefined;

/**
 * What a quit names while the page has not reported a project, once a quit was refused: the project that is open
 * instead, which the user was told about, or, if the core refused for another reason (a copy under way), the one that
 * quit named. A page that never reports could not be quit otherwise.
 */
let toldOpening: string | undefined;

/**
 * The core changed state, so what the page reported and what a close named belong to a core that is gone:
 * the next core opens the project again under a new opening, and a quit naming the last one, or `none`, would be
 * refused. Runs on every state, `ready` included: a report the page sent just before it heard of the stop can
 * arrive late, and it can only read the new project after `ready`.
 */
function forgetRendered(): void {
  if (rendered !== undefined) log.info("the core changed state; waiting for the page to say which project it shows");
  rendered = undefined;
  closeIntentOpening = undefined;
  quitOpening = undefined;
  toldOpening = undefined;
}

/** The opening the UI last reported on screen: `none` when it shows no project, undefined while not known. */
function renderedOpening(): string | undefined {
  if (rendered === undefined) return undefined;
  return rendered === null ? "none" : rendered.opening;
}

/**
 * Save as from the close prompt: true once the core has saved the project of `snapshot`. A warning the core
 * returns with a successful save (a step after the move failed) is shown before the window closes, so the
 * user reads it. `jobs` are the unfinished jobs the question named: they go on until a folder
 * is chosen, then the core cancels them, waits for them and saves.
 */
async function saveUntitledAs(win: BrowserWindow, snapshot: CloseSnapshot, jobs: readonly string[]): Promise<boolean> {
  const { opening, folder } = snapshot;
  console.info("[shell] close: Save as chosen");
  const { canceled, filePath } = await dialog.showSaveDialog(win, { title: "Save project as" });
  if (canceled || !filePath) {
    console.info("[shell] close: Save as dialog cancelled, the window stays open");
    return false;
  }
  try {
    // Names the snapshot's opening and folder: another project open by now is refused, not saved.
    const saved = await saveAsWithJobs(win, { folder, target: filePath }, opening, jobs);
    if (!saved) {
      console.info("[shell] close: Save as given up for the jobs that started since, the window stays open");
      return false;
    }
    console.info("[shell] close: project saved");
    quitOpening = opening; // Save as keeps the opening
    if (saved.warning) {
      log.warning("close: the project was saved, but a step after the save failed");
      if (!win.isDestroyed()) {
        await dialog.showMessageBox(win, {
          type: "warning",
          message: "The project was saved, with a warning.",
          detail: saved.warning,
          buttons: ["OK"],
          noLink: true,
        });
      }
    }
    return true; // the page is asked next, and stops for job results that are not saved
  } catch (error) {
    const message = errorMessage(error);
    // The message can quote paths: the log keeps the error's kind only; the dialog shows it.
    log.warning(`close: Save as failed (${errorType(error)}), the window stays open`);
    if (!win.isDestroyed()) {
      await dialog.showMessageBox(win, { type: "error", message: "The project could not be saved.", detail: message, noLink: true });
    }
    return false;
  }
}

/** What the close question reads of the core's answer to Save as. */
interface SavedAs {
  /** What did not go through after the save. */
  warning?: string | null;
}

/** How long the close question waits for the list of jobs. */
const JOBS_READ_MS = 5_000;

/** Ids of the queued and running jobs of `opening`, or null when the core does not say (in time). */
async function unfinishedJobs(opening: string): Promise<string[] | null> {
  try {
    const { jobs } = (await coreRequest("GET", "/jobs", undefined, opening, {}, JOBS_READ_MS)) as { jobs: { id: string; state: string }[] };
    return jobs.filter((job) => job.state === "queued" || job.state === "running").map((job) => job.id);
  } catch (error) {
    // Asked without them: Save as then cancels nothing, and is refused while a job is unfinished.
    log.warning(`close: the jobs could not be read (${errorType(error)})`);
    return null;
  }
}

const jobsText = (jobs: number): string => (jobs === 1 ? "1 job is" : `${jobs} jobs are`);

/** What the close question says about unfinished jobs: closing stops them, whichever answer saves or not. */
function closeJobsText(jobs: number): string {
  if (jobs === 0) return "";
  return `\n\n${jobsText(jobs)} still queued or running. Save as… and Don't save both cancel ${jobs === 1 ? "it" : "them"}. `
    + "With Save as…, results already finished are in the saved project.";
}

/**
 * Sends Save as with the jobs the user agreed to cancel. While a job they have not seen is unfinished the core
 * cancels nothing and refuses: the jobs are read again and the user is asked with the new number, for the folder
 * already chosen. Null when they do not agree. Every other error reaches the caller.
 */
async function saveAsWithJobs(
  win: BrowserWindow, body: { folder: string; target: string }, opening: string, confirmed: readonly string[],
): Promise<SavedAs | null> {
  let jobs = confirmed;
  let sentAgain = false;
  for (;;) {
    try {
      return (await coreRequest("POST", "/project/save-as", { ...body, ...(jobs.length > 0 && { cancelJobs: jobs }) }, opening)) as SavedAs;
    } catch (error) {
      // A request that names no job gets the plain refusal of a direct Save as.
      const refused = error instanceof CoreRequestError
        && (error.type === "JobsNotConfirmedError" || (jobs.length === 0 && error.type === "CleanupConflict"));
      if (!refused || win.isDestroyed()) throw error;
      const now = await unfinishedJobs(opening);
      if (now === null || win.isDestroyed()) throw error;
      if (now.every((id) => jobs.includes(id))) {
        // The new job ended before the list was read. Once in a row, so an endless refusal shows its reason.
        if (sentAgain) throw error;
        sentAgain = true;
        console.info("[shell] close: Save as was refused for a new job that has ended; sent again");
        continue;
      }
      sentAgain = false;
      console.info(`[shell] close: jobs started since the question; asking again for ${now.length} job(s)`);
      const { response } = await dialog.showMessageBox(win, {
        type: "question",
        message: `${jobsText(now.length)} still queued or running`,
        detail: "Jobs started since you were asked. Nothing was cancelled or saved. "
          + `Saving the project cancels ${now.length === 1 ? "it" : "them"}, and results already finished are in the saved project.`,
        buttons: ["Cancel jobs and save", "Go back"],
        defaultId: 1,
        cancelId: 1,
        noLink: true,
      });
      if (response !== 0 || win.isDestroyed()) return null;
      jobs = now;
    }
  }
}

/**
 * Don't save from the close prompt: `close` once the core has discarded the project of `snapshot`, or the
 * user closes anyway; `ask-again` when the core refused because the project moved past the revision the
 * user saw (the snapshot is refreshed for the next question).
 */
async function discardUntitled(win: BrowserWindow, snapshot: CloseSnapshot): Promise<"close" | "stay" | "ask-again"> {
  const { opening } = snapshot;
  console.info("[shell] close: Don't save chosen");
  try {
    const answer = (await coreRequest("POST", "/project/close", undefined, opening, { "X-Project-Revision": String(snapshot.revision) })) as { warning?: string } | null;
    // Set before any dialog so a core restart while the warning is up cannot be overwritten on return.
    quitOpening = "none";
    if (answer?.warning && !win.isDestroyed()) {
      log.warning("close: untitled project could not be discarded; kept");
      await dialog.showMessageBox(win, {
        type: "warning",
        message: "The untitled project could not be discarded.",
        detail: answer.warning,
        buttons: ["OK"],
        noLink: true,
      });
    } else {
      console.info("[shell] close: untitled project discarded");
    }
    return "close";
  } catch (error) {
    const message = errorMessage(error);
    // The message can quote paths: the log keeps the error's kind only; the dialogs show it.
    log.warning(`close: discarding the untitled project failed (${errorType(error)})`);
    if (win.isDestroyed()) return "stay";
    if (error instanceof CoreRequestError && error.type === "DiscardNotConfirmedError") {
      // Never delete work the user has not seen: ask again only once the UI shows the newer revision.
      const fresh = await renderedPast(snapshot);
      if (fresh) return "ask-again";
      await dialog.showMessageBox(win, {
        type: "info",
        message: "The open project changed.",
        detail: "The window stays open. Check the project and close again.",
        noLink: true,
      });
      return "stay";
    }
    if (error instanceof CoreRequestError && error.refusedForOpening) {
      // Another project is open now, or Save as copies: closing anyway would quit a project the user
      // did not answer for. The window stays open and the UI shows what is open.
      await dialog.showMessageBox(win, {
        type: "info",
        message: "The open project changed.",
        detail: `${message}\n\nThe window stays open. Check the project and close again.`,
        noLink: true,
      });
      return "stay";
    }
    // Closing anyway keeps the project: the next launch offers it again.
    const { response } = await dialog.showMessageBox(win, {
      type: "error",
      message: "The untitled project could not be discarded.",
      detail: `${message}\n\nIf you close anyway, the project opens again at the next launch.`,
      buttons: ["Keep open", "Close anyway"],
      defaultId: 0,
      cancelId: 0,
      noLink: true,
    });
    console.info(`[shell] close: ${response === 1 ? "closing anyway" : "the window stays open"}`);
    if (response !== 1) return "stay";
    // The untitled project stays open: the quit names it, so a project opened while this question was up
    // is not the one quit.
    quitOpening = opening;
    return "close";
  }
}

/** How long Don't save, refused for an older revision, waits for the UI to show the newer one. */
const RENDERED_CATCH_UP_MS = 5_000;

/**
 * After Don't save was refused for an older revision: waits until the UI reports the same untitled project
 * at a newer revision (it shows what was added), then moves `snapshot` to that revision and answers true.
 * The shell never reads the revision itself: a question answered for a revision the user never saw could
 * discard it. False when the UI does not catch up in time or shows another
 * project: the window then stays open.
 */
async function renderedPast(snapshot: CloseSnapshot): Promise<boolean> {
  const deadline = Date.now() + RENDERED_CATCH_UP_MS;
  for (;;) {
    const shown = rendered;
    if (shown && shown.opening === snapshot.opening && shown.folder === snapshot.folder && shown.revision > snapshot.revision) {
      if (!shown.unsaved) return false;
      console.info("[shell] close: the UI shows the untitled project's newer revision; asking again");
      snapshot.revision = shown.revision;
      return true;
    }
    if (Date.now() >= deadline) {
      log.warning("close: the UI did not show the untitled project's newer revision in time; the window stays open");
      return false;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}

/** A refusal from the core: its error `type` (such as `ProjectChangedError`) and HTTP status. */
class CoreRequestError extends Error {
  readonly type: string | null;
  readonly status: number;
  constructor(message: string, type: string | null, status: number) {
    super(message);
    this.name = "CoreRequestError";
    this.type = type;
    this.status = status;
  }

  /** Refused because the request's opening is no longer open, or Save as copies (409). */
  get refusedForOpening(): boolean {
    return this.status === 409 && ["ProjectChangedError", "NoProjectOpenError", "ProjectSavingError"].includes(this.type ?? "");
  }
}

/**
 * A JSON request to the core with its token; throws with the core's error message. `opening` names the
 * opening the request was made for (`X-Project-Opening`): the core refuses a change without one (428)
 * and one for another opening (409). `timeoutMs` ends the wait for an answer; without it there is no limit.
 */
async function coreRequest(
  method: "GET" | "POST",
  route: string,
  body?: unknown,
  opening?: string,
  extra: Record<string, string> = {},
  timeoutMs?: number,
): Promise<unknown> {
  const endpoint = core.status.endpoint;
  if (!endpoint) throw new Error("The core is not running.");
  let response: Response;
  try {
    response = await fetch(`${endpoint.baseUrl}${route}`, {
      method,
      headers: {
        Authorization: `Bearer ${endpoint.token}`,
        ...(opening !== undefined && { "X-Project-Opening": opening }),
        ...extra,
        ...(body !== undefined && { "Content-Type": "application/json" }),
      },
      ...(body !== undefined && { body: JSON.stringify(body) }),
      ...(timeoutMs !== undefined && { signal: AbortSignal.timeout(timeoutMs) }),
    });
  } catch (error) {
    throw new Error(`The core did not answer (${errorMessage(error)}).`, { cause: error });
  }
  if (!response.ok) {
    const answer = (await response.json().catch(() => null)) as { error?: { message?: string; type?: string } } | null;
    throw new CoreRequestError(answer?.error?.message ?? `${method} ${route} answered ${response.status}.`, answer?.error?.type ?? null, response.status);
  }
  if (response.status === 204) {
    const warning = response.headers.get(PROJECT_WARNING_HEADER);
    return warning ? { warning } : null;
  }
  return response.json();
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** The kind of a failed request, for the log: the core's error type, never its message. */
function errorType(error: unknown): string {
  return error instanceof CoreRequestError ? `${error.type ?? "error"} ${error.status}` : "no answer";
}

// A release installer replaces one shared app bundle. Keep a single release instance so it
// cannot replace the app while a different instance still has jobs or unsaved project edits.
if (updater) {
  if (!app.requestSingleInstanceLock()) app.exit(0);
  app.on("second-instance", () => {
    if (!mainWindow || updates.status.state === "installing") return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  });
}
let installerStarted = false;
const updates = new Updates(updater, (status) => send("update.status", status), async (opening) => {
  if (!updater || quitting) throw new Error("The app is already closing.");
  // The opening the user confirmed in (the UI sends it); the core refuses if another one is open by now.
  await core.stopForUpdate(opening ?? core.opening);
  try {
    await updater.install(() => { installerStarted = true; });
  } catch (error) {
    installerStarted = false;
    void core.start();
    throw error;
  }
});
const handlers = createHandlers(
  () => mainWindow,
  core,
  updates,
  { store: secretStore, handOver: secretsHandOver },
  { logger, diagnostic, refreshDiagnostic: () => diagnosticMode.refresh() },
  (project) => { rendered = project; },
  (answer) => pageAnswer?.(answer),
);
ipcMain.handle(IPC_INVOKE, (event, command: unknown, args: unknown) => {
  if (command === "log.write") {
    // `dispatch` checks the record first: an invalid one is refused and never charged. A valid one
    // is charged the exact bytes of its formatted line; over the budget it is dropped and
    // counted, and answered like a written line (logging never fails the UI).
    const sender = event.sender.id;
    const charged: typeof handlers = {
      ...handlers,
      "log.write": (record) => {
        writeRendererRecord(logger, record, diagnostic(), (bytes) => rendererMayLog(sender, bytes));
        return null;
      },
    };
    return dispatch(charged, command, args);
  }
  return dispatch(handlers, command, args);
});
core.onStatus((status) => {
  registerSecret(status.endpoint?.token);
  // By default a fixed category and an error code (`CoreFailure`); the message, which can hold a
  // path, an OS message or the core's error output, only in diagnostic mode.
  const failure = status.state === "failed" && core.failure ? ` (${core.failure.kind}${core.failure.code !== null ? `, ${String(core.failure.code)}` : ""})` : "";
  // The message carries the core's stderr: kept by the child-line policy (`childText`), like the
  // core keeps its own children's output.
  const text = `core ${status.state}${failure}${diagnostic() && status.message ? `: ${childText(status.message)}` : ""}`;
  if (status.state === "failed") log.error(text);
  else log.info(text);
  if (status.state !== "ready") secretsHandOver.coreGone();
  forgetRendered(); // before the page hears of it
  send("core.status", status);
});

app.on("window-all-closed", () => app.quit());
// Write the queued log lines before the process ends: quit waits for the logger's one
// serialized drain, so an append or rotation in flight finishes and the lines after it follow in
// order; nothing is written beside it. Bounded, so a disk that never answers cannot keep the app
// from quitting. The normal quit drains in before-quit (after the core stops); will-quit holds the
// quit only when lines are still queued or being written (another quit path, such as an update).
const LOG_FLUSH_AT_QUIT_MS = 3_000;
function flushLogBounded(): Promise<void> {
  let timer: NodeJS.Timeout | undefined;
  const bounded = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, LOG_FLUSH_AT_QUIT_MS);
  });
  return Promise.race([logger.flush(), bounded]).finally(() => clearTimeout(timer));
}
let logFlushedAtQuit = false;
app.on("will-quit", (event) => {
  if (logFlushedAtQuit || !logger.busy) return;
  event.preventDefault();
  void flushLogBounded().finally(() => {
    logFlushedAtQuit = true;
    app.quit();
  });
});
let quitting = false;
app.on("before-quit", (event) => {
  if (updates.status.state === "installing") {
    if (!installerStarted) event.preventDefault();
    return;
  }
  if (quitting) return;
  // Close the window first: it may ask to save an untitled project, and Cancel keeps the app open.
  // Its close quits again (window-all-closed) with no window left.
  if (mainWindow && !mainWindow.isDestroyed()) {
    event.preventDefault();
    mainWindow.close();
    return;
  }
  // Stop the core before exiting so no sidecar outlives the app. It shuts down gracefully first
  //: running jobs are cancelled and recorded; it is killed only if it does not exit in time.
  // The shutdown names the opening the user quit: the one the close prompt left (`quitOpening`), else the
  // one on screen when the window was closed. While the UI has not reported a project, it is the one the last
  // refusal left (`toldOpening`), else the one the core started with. A project opened meanwhile is not
  // stopped: the core refuses, and the window opens again.
  const expected = quitOpening ?? closeIntentOpening ?? toldOpening ?? core.startOpening;
  quitOpening = undefined;
  closeIntentOpening = undefined;
  log.info(`quitting: stopping the core (opening ${expected ?? "unknown"})`);
  quitting = true;
  event.preventDefault();
  const began = Date.now();
  void core
    .stop("stopped", { ...(expected !== undefined && { expected }), keepOnRefusal: true })
    .then(async (outcome) => {
      const ms = Date.now() - began;
      if (outcome === "refused") {
        const reason = core.lastRefusal;
        log.warning(`quitting: the core refused the shutdown (${reason ?? "busy"}); the app stays open`);
        quitting = false;
        toldOpening = reason === "stale" ? core.opening : expected;
        // What the closed window showed says nothing about the new one: a quit before the new page has reported would
        // name it again and be refused again. That quit waits for the page instead (`pageReported`).
        rendered = undefined;
        log.info("quitting: opening the window again; waiting for the page to say which project it shows");
        mainWindow = createWindow();
        await dialog.showMessageBox(mainWindow, {
          type: "info",
          message: "The app did not quit.",
          detail: shutdownRefusalMessage(reason, false),
          noLink: true,
        });
        return false;
      }
      if (outcome === "killed") log.warning(`quitting: the core was killed: still starting, or no graceful exit in time (${ms} ms)`);
      else log.info(`quitting: core stopped (${outcome}, ${ms} ms)`);
      return true;
    })
    .then(async (quit) => {
      if (!quit) return;
      await flushLogBounded();
      app.quit();
    }, () => {
      app.quit();
    });
});

/** Console messages about Content-Security-Policy violations, kept in test mode only. */
const cspViolations: string[] = [];

if (TEST) {
  // Lets the Electron tests find the core's process (to simulate a crash) and check that the UI
  // ran without breaking its Content-Security-Policy. Test mode only.
  (globalThis as { __komaDirectorTest?: unknown }).__komaDirectorTest = {
    corePid: () => core.pid,
    coreSaving: () => core.saving,
    coreOpening: () => core.opening ?? null,
    coreRefusal: () => core.lastRefusal,
    cspViolations: () => cspViolations.slice(),
  };
}

void app.whenReady().then(() => {
  // A question about jobs would hold up the shutdown.
  powerMonitor.on("shutdown", () => {
    log.info("the computer is shutting down; a close asks nothing about jobs");
    shutdownAt = Date.now();
  });
  nativeTheme.themeSource = readInitialTheme();
  nativeTheme.on("updated", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setBackgroundColor(windowBackground(nativeTheme.shouldUseDarkColors));
    }
  });
  serveUi();
  Menu.setApplicationMenu(buildMenu((command) => {
    // A click names the opening announced when it happened: the UI drops a project command, Undo and Redo for
    // another one than it shows.
    const opening = core.opening;
    if (updates.status.state !== "installing") send("menu.command", { command, ...(opening !== undefined && { opening }) });
  }));
  mainWindow = createWindow();
  void core.start();
  if (readInitialSetting(UPDATE_CHECK_ON_LAUNCH) !== false) void updates.check();
});
