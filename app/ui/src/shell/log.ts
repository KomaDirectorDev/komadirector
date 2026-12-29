/**
 * The UI's logger (docs/logging.md): each record goes to the shell's log file over `log.write`,
 * where the shell adds the time and `renderer` as the source and redacts secrets.
 *
 *   import { uiLog } from "../shell/log.ts";
 *   uiLog("frame/projectCommands").warning("project.command-failed", { error: reason });
 *
 * A record is a closed event (`UiLogEvent` in the shell contract) with typed fields: by default the
 * shell writes only those, in its own words. The free fields (`message`, `project`, `job`, and this
 * logger's module) are written only in diagnostic mode. Fire and forget: logging never throws and
 * never waits. Never pass secret values (keys, tokens); the shell redacts what it recognises, but the
 * rule is not to send them.
 */
import type { MenuCommand, UiLogEvent, UiNotRunReason } from "@komadirector/shell-contract";
import { getShell } from "./index.ts";
import { errorKind, fit } from "./log-message.ts";

export type UiLogLevel = "debug" | "info" | "warning" | "error";
/** The fields of one record: typed ones are always written, free ones only in diagnostic mode. */
export interface UiLogFields {
  /** The error the event is about: only its kind is sent as a typed field (`errorKind`). */
  error?: unknown;
  /** The command the event is about, and why it was not run: both typed, always written. */
  command?: MenuCommand;
  reason?: UiNotRunReason;
  /** Diagnostic mode only: free text, such as the error's message. */
  message?: string;
  /** Diagnostic mode only: context ids. */
  project?: string;
  job?: string;
}
export type UiLogger = Record<UiLogLevel, (event: UiLogEvent, fields?: UiLogFields) => void>;

/** A logger for one UI module (`module`: letters, digits and `. / : - _`, such as `frame/TopBar`). */
export function uiLog(module: string): UiLogger {
  const at = (level: UiLogLevel) => (event: UiLogEvent, fields: UiLogFields = {}) => {
    const { error, command, reason, message, project, job } = fields;
    getShell()
      .invoke("log.write", {
        level,
        event,
        module,
        ...("error" in fields && { error: errorKind(error) }),
        ...(command !== undefined && { command }),
        ...(reason !== undefined && { reason }),
        ...(message !== undefined && { message: fit(message) }),
        ...(project !== undefined && { project }),
        ...(job !== undefined && { job }),
      })
      .catch(() => undefined);
  };
  return { debug: at("debug"), info: at("info"), warning: at("warning"), error: at("error") };
}
