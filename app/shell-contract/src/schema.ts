import { z } from "zod";

/** JSON value: the only kind of data that crosses the contract. */
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

/** An absolute path on Windows (`C:\…`, `\\server\…`) or POSIX (`/…`). Shells only deal in absolute paths. */
export const AbsolutePath = z
  .string()
  .regex(/^(?:\/|[A-Za-z]:[\\/]|\\\\)/, "must be an absolute path");

export const ShellKind = z.enum(["electron", "mock", "tauri"]);
export type ShellKind = z.infer<typeof ShellKind>;

/** UI theme preference: follow the OS (`system`) or force `light` / `dark`. */
export const Theme = z.enum(["system", "light", "dark"]);
export type Theme = z.infer<typeof Theme>;

export const AppInfo = z.object({
  name: z.string(),
  version: z.string(),
  /** Operating system as Node reports it (`win32`, `darwin`, `linux`), or `browser` for the mock shell. */
  platform: z.string(),
  shell: ShellKind,
});
export type AppInfo = z.infer<typeof AppInfo>;

export const CoreEndpoint = z.object({ baseUrl: z.url(), token: z.string().min(16) });
export type CoreEndpoint = z.infer<typeof CoreEndpoint>;

/**
 * The core sidecar as the shell sees it. `endpoint` is set only while `ready`; a new launch
 * gets a new port and token. `message` explains `stopped` and `failed`.
 */
export const CoreStatus = z.object({
  state: z.enum(["starting", "ready", "stopped", "failed"]),
  endpoint: CoreEndpoint.nullable(),
  message: z.string().nullable(),
});
export type CoreStatus = z.infer<typeof CoreStatus>;

export const FileFilter = z.object({ name: z.string(), extensions: z.array(z.string().regex(/^[A-Za-z0-9*]+$/)) });

export const OpenDialogArgs = z.object({
  kind: z.enum(["file", "directory"]),
  title: z.string().optional(),
  multiple: z.boolean().optional(),
  filters: z.array(FileFilter).optional(),
  defaultPath: AbsolutePath.optional(),
});
/** Chosen paths; empty when the user cancelled. */
export const OpenDialogResult = z.object({ paths: z.array(AbsolutePath) });

export const SaveDialogArgs = z.object({
  title: z.string().optional(),
  filters: z.array(FileFilter).optional(),
  defaultPath: AbsolutePath.optional(),
  /**
   * A file name to suggest: in the folder `defaultPath` then names, or in the dialog's own
   * folder without one.
   */
  defaultName: z.string().regex(/^[^\\/]+$/, "must be a file name").optional(),
});
/** The chosen path, or `null` when the user cancelled. */
export const SaveDialogResult = z.object({ path: AbsolutePath.nullable() });

export const UpdateStatus = z.object({
  /** `unsupported`: this build cannot update itself (development, mock). */
  state: z.enum(["unsupported", "idle", "checking", "none", "available", "downloading", "downloaded", "installing", "failed"]),
  version: z.string().nullable(),
  message: z.string().nullable(),
});
export type UpdateStatus = z.infer<typeof UpdateStatus>;

/** A core app-setting shared by the native startup check and the settings UI. */
export const UPDATE_CHECK_ON_LAUNCH = "updates.checkOnLaunch";

/** Menu items the shell shows. The UI decides what each does; the shell only reports the click. */
export const MenuCommand = z.enum([
  "project.new",
  "project.open",
  "project.save",
  "project.saveAs",
  "project.close",
  "edit.undo",
  "edit.redo",
  "app.settings",
  "workspace.arrange",
  "workspace.fill",
  "workspace.timeline",
  "help.about",
  "help.openLogs",
]);
export type MenuCommand = z.infer<typeof MenuCommand>;

/** Menu items disabled before the UI's first `menu.setDisabled`: no project is known to be open yet. */
export const MENU_DISABLED_AT_START: readonly MenuCommand[] = ["project.save", "project.saveAs", "edit.undo", "edit.redo"];

/** A project opening as the core names it (`X-Project-Opening`): an id, or `none` for the empty state. */
export const Opening = z.string().min(1).max(200);

/**
 * The project the UI shows: its opening, folder and revision, and whether it is an untitled project
 * with content. The shell compares it with the core's announcement before it asks about closing, so a
 * question never acts on a project the user was not looking at. `null` when no project is shown.
 */
export const RenderedProject = z.object({
  opening: Opening,
  folder: AbsolutePath,
  revision: z.number().int().min(0),
  unsaved: z.boolean(),
}).nullable();
/** The project the UI shows, or `null` (see the `RenderedProject` schema). */
export type RenderedProject = z.infer<typeof RenderedProject>;

/**
 * Secrets the shell keeps in the OS credential store and hands to the core in memory.
 * Each name is the environment variable plugins read; the core accepts the same list (`PUT /runtime/env`).
 */
export const SecretName = z.enum(["GEMINI_API_KEY", "KOMADIRECTOR_COMFYUI_TOKEN"]);
export type SecretName = z.infer<typeof SecretName>;

/** A secret's value: one non-empty line, no NUL (the core's `check_secret` applies the same limits). */
export const SecretValue = z
  .string()
  .max(4096, "is too long")
  .refine((v) => v.trim().length > 0, "is empty")
  .refine((v) => !/[\0\r\n]/.test(v), "contains a control character");

/**
 * What `secrets.status` reports: never a value. `available` is false when this computer offers no
 * encrypted storage (then `secrets.set` fails and the user sets environment variables instead).
 */
export const SecretsStatus = z.object({
  available: z.boolean(),
  /** Every known name, so the UI can list them; `set` only says whether one is stored. */
  secrets: z.record(SecretName, z.object({ set: z.boolean() })),
});
export type SecretsStatus = z.infer<typeof SecretsStatus>;

/** Log levels the UI may write at; the shell's log file uses the same names. */
export const LogLevel = z.enum(["debug", "info", "warning", "error"]);
export type LogLevel = z.infer<typeof LogLevel>;

/**
 * What the UI may log by default: a closed set of events. The shell writes each with its own
 * text; adding one means adding its text to the shell (`app/shell-electron/src/log.ts`).
 */
export const UiLogEvent = z.enum([
  "project.command-failed",
  "project.command-not-run",
  "project.changed-refused",
  "project.opening-unknown",
  "core.status-failed",
  "core.health-retrying",
  "core.health-failed",
  "core.health-recovered",
  "core.reconnect-requested",
  "core.restart-requested",
  "core.restart-failed",
]);
export type UiLogEvent = z.infer<typeof UiLogEvent>;

/** An error's kind as the UI reports it: a built-in or the app's own error class, else `other`. */
export const UiErrorKind = z.enum([
  "Error",
  "TypeError",
  "RangeError",
  "SyntaxError",
  "ReferenceError",
  "AbortError",
  "ShellError",
  "CoreError",
  "other",
]);
export type UiErrorKind = z.infer<typeof UiErrorKind>;

/**
 * Why a project command the user chose was not run: another one was under way, it was already being
 * done (a double click), or it was chosen for another project than the one shown.
 */
export const UiNotRunReason = z.enum(["busy", "repeated", "project-changed"]);
/** Why a project command was not run (see the `UiNotRunReason` schema). */
export type UiNotRunReason = z.infer<typeof UiNotRunReason>;

/**
 * One record from the UI for the app log (docs/logging.md). By default the shell writes only
 * the `event` and the typed fields (`error`, `command`, `reason`), with its own text. The free fields (`module`,
 * `message`, `project`, `job`) are written only in diagnostic mode, redacted. Never put secret
 * values here.
 */
export const LogWriteArgs = z.object({
  level: LogLevel,
  event: UiLogEvent,
  /** The kind of error the event is about, when there is one. */
  error: UiErrorKind.optional(),
  /** The command the event is about, and why it was not run (`project.command-not-run`). */
  command: MenuCommand.optional(),
  reason: UiNotRunReason.optional(),
  /** Diagnostic mode only: where in the UI, such as `frame/projectCommands`. */
  module: z.string().min(1).max(100).regex(/^[\w./:-]+$/, "letters, digits and . / : - _ only").optional(),
  /** Diagnostic mode only: free text, such as an error message. */
  message: z.string().max(8000).optional(),
  /** Diagnostic mode only: context ids for the line, when known. */
  project: z.string().max(200).optional(),
  job: z.string().max(100).optional(),
});
export type LogWriteArgs = z.infer<typeof LogWriteArgs>;

/** What `log.mode` reports: whether the shell writes diagnostic (raw) text now. */
export const LogMode = z.object({ diagnostic: z.boolean() });
export type LogMode = z.infer<typeof LogMode>;

const Void = z.null();

/** `core.restart` arguments: the opening the restart was asked in (`none`: no project), or `null` (recovery). */
export const CoreRestartArgs = z.object({ opening: Opening }).nullable();
/** The arguments `core.restart` takes (see the `CoreRestartArgs` schema). */
export type CoreRestartArgs = z.infer<typeof CoreRestartArgs>;

/** Command name → argument and result schemas. Commands without arguments take `null`. */
export const commands = {
  "app.info": { args: Void, result: AppInfo },
  "core.status": { args: Void, result: CoreStatus },
  /**
   * Stops the core and starts it again; resolves with the new status once it is ready or failed. `opening`
   * names the project on screen when the user asked (added in contract 2): a live core that has
   * another opening open by then is not restarted (the shell refuses, and so does the core). `null` is a
   * recovery restart from the core gate, where no project is shown. One restart runs at a time.
   */
  "core.restart": { args: CoreRestartArgs, result: CoreStatus },
  "dialog.open": { args: OpenDialogArgs, result: OpenDialogResult },
  "dialog.save": { args: SaveDialogArgs, result: SaveDialogResult },
  /** Shows the file or folder in the OS file manager. */
  "path.reveal": { args: z.object({ path: AbsolutePath }), result: Void },
  /** Opens the file with the OS's default app for it, such as a finished video in a player. */
  "path.open": { args: z.object({ path: AbsolutePath }), result: Void },
  /**
   * Sets the window title; `project` reports the project on screen with it (added in contract 2). `null` says
   * that no project is open; a UI that does not know yet (it is still reading) leaves `project` out.
   */
  "window.setTitle": { args: z.object({ title: z.string().max(200), project: RenderedProject.optional() }), result: Void },
  /**
   * The answer to a `window.closing` event, with its `request` number. `proceed`: what was being typed is
   * saved, or the user gives it up; false keeps the window open, and the UI says why. `project` is the project on
   * screen after that, as `window.setTitle` reports it; a UI that cannot know it (no core answers) leaves it out, and
   * the quit then names no project the user did not see. `unapplied` names what is only on screen, such as "the
   * intent (Save intent)": the shell's question about an untitled project shows it.
   */
  "window.closeAnswer": {
    args: z.object({
      request: z.number().int(),
      proceed: z.boolean(),
      project: RenderedProject.optional(),
      unapplied: z.array(z.string().max(200)).max(20).optional(),
    }),
    result: Void,
  },
  /**
   * Closes the window as the user does, once the user agreed to cancel the jobs under way: the page is asked
   * again (`window.closing`), so nothing that changed meanwhile is lost without a word.
   */
  "window.close": { args: Void, result: Void },
  /**
   * The menu items shown disabled from now on; every other command's item is enabled. The UI decides
   * which, from the project it shows, and reports each change; the shell only shows them. Until the first
   * report, and while no UI is loaded, a shell shows `MENU_DISABLED_AT_START`.
   */
  "menu.setDisabled": { args: z.object({ commands: z.array(MenuCommand) }), result: Void },
  "window.setTheme": { args: z.object({ theme: Theme }), result: Void },
  "update.status": { args: Void, result: UpdateStatus },
  "update.check": { args: Void, result: UpdateStatus },
  "update.download": { args: Void, result: UpdateStatus },
  /**
   * Restarts into a downloaded update if it is safe to stop the app. `opening`: the opening on screen when
   * the user confirmed; the core refuses the restart if another one is open by then.
   */
  "update.apply": { args: z.object({ hasUnsavedChanges: z.boolean(), opening: Opening.optional() }), result: Void },
  /**
   * Stores a secret encrypted and hands the current secrets to the core. Fails with `NotSupported`
   * when encryption is not available; never stores plain text. No command returns a value.
   */
  "secrets.set": { args: z.object({ name: SecretName, value: SecretValue }), result: SecretsStatus },
  /** Removes a stored secret and hands the current secrets to the core. */
  "secrets.clear": { args: z.object({ name: SecretName }), result: SecretsStatus },
  "secrets.status": { args: Void, result: SecretsStatus },
  /** Writes one line to the app log. Lines below the log level are dropped. */
  "log.write": { args: LogWriteArgs, result: Void },
  /**
   * The shell's diagnostic logging mode, read again from the stored setting before answering,
   * so after a settings change it reports the mode the shell writes with from now on. The UI keeps the
   * diagnostic warning up until both the core and this report the mode off.
   */
  "log.mode": { args: Void, result: LogMode },
  /** Opens the app log folder in the OS file manager, so the user can send the logs. */
  "log.openFolder": { args: Void, result: Void },
} as const satisfies Record<string, { args: z.ZodType; result: z.ZodType }>;

/** Event name → payload schema. */
export const events = {
  "core.status": CoreStatus,
  "update.status": UpdateStatus,
  /** Files or folders dropped on the window, as absolute paths. */
  "file.drop": z.object({ paths: z.array(AbsolutePath).min(1) }),
  /**
   * A menu click. `opening`: the opening the core had announced when it was clicked; the UI ignores
   * a `project.` or `edit.` command whose opening is not the one it shows.
   */
  "menu.command": z.object({ command: MenuCommand, opening: Opening.optional() }),
  /**
   * The user closes the window or quits, and the page held it back (`beforeunload`): save what is being typed and
   * answer with `window.closeAnswer`. A shell bounds its wait, so a page that hangs cannot stop a quit.
   * `saved`: sent a second time because Save as in the shell's question just saved the untitled project: the window
   * closes only if nothing on screen is missing from the copy, or the user gives it up.
   * `shutdown`: the computer is shutting down, so the page asks nothing about jobs under way.
   */
  "window.closing": z.object({ request: z.number().int(), saved: z.boolean().optional(), shutdown: z.boolean().optional() }),
} as const satisfies Record<string, z.ZodType>;

type Commands = typeof commands;
type Events = typeof events;
export type CommandName = keyof Commands;
export type CommandArgs<K extends CommandName> = z.input<Commands[K]["args"]>;
export type CommandResult<K extends CommandName> = z.output<Commands[K]["result"]>;
export type EventName = keyof Events;
export type EventPayload<K extends EventName> = z.output<Events[K]>;
export type Unsubscribe = () => void;

/** Argument list of a command: none for `null`, otherwise exactly one argument object. */
export type InvokeArgs<K extends CommandName> = CommandArgs<K> extends null ? [] : [args: CommandArgs<K>];

export const COMMAND_NAMES = Object.keys(commands) as CommandName[];
export const EVENT_NAMES = Object.keys(events) as EventName[];

export function isCommandName(name: unknown): name is CommandName {
  return typeof name === "string" && Object.hasOwn(commands, name);
}

export function isEventName(name: unknown): name is EventName {
  return typeof name === "string" && Object.hasOwn(events, name);
}
