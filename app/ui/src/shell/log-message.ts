// The UI's log fields: kept apart from log.ts so they are unit tested without a shell.
import type { UiErrorKind } from "@komadirector/shell-contract";

/** The longest message the shell takes (the contract's limit). */
export const MAX_UI_MESSAGE_CHARS = 8000;

/**
 * An oversized message is replaced, not cut: the shell redacts the whole record, and a cut here
 * could leave the start of a secret that redaction no longer recognises.
 */
export function fit(message: string): string {
  return message.length <= MAX_UI_MESSAGE_CHARS ? message : `(a message of ${message.length} characters, not logged)`;
}

/**
 * The kind of `reason` for the `error` field of a log record: its class name when the contract
 * knows it (`TypeError`, `ShellError`, `CoreError`, …), otherwise `other`. Never its message.
 */
export function errorKind(reason: unknown): UiErrorKind {
  const name = reason instanceof Error ? reason.name : "";
  return Object.hasOwn(KNOWN_ERRORS, name) ? (name as UiErrorKind) : "other";
}

/** Every `UiErrorKind` but `other` (the type keeps this list and the contract's in step). */
const KNOWN_ERRORS = {
  Error: true,
  TypeError: true,
  RangeError: true,
  SyntaxError: true,
  ReferenceError: true,
  AbortError: true,
  ShellError: true,
  CoreError: true,
} as const satisfies Record<Exclude<UiErrorKind, "other">, true>;
