/**
 * Bridge-level names and types without any validation code, for code that must stay tiny
 * (Electron's sandboxed preload). Re-exported by the package root.
 */
import type { Json, ShellKind } from "./schema.ts";

export type ShellErrorType = "UnknownCommand" | "InvalidArgs" | "NotSupported" | "Failed";
export interface ShellErrorData {
  type: ShellErrorType;
  message: string;
}

/** What `invoke` on a bridge resolves with: errors travel as data, so no shell loses their type. */
export type BridgeResult = { ok: true; value: Json } | { ok: false; error: ShellErrorData };

/**
 * The raw object a shell provides: Electron's preload injects it under {@link BRIDGE_KEY},
 * `shell-mock` creates one in the page, a Tauri adapter would wrap `invoke`/`listen`.
 * Untyped on purpose; `createShell` turns it into the typed `Shell`.
 */
export interface ShellBridge {
  readonly kind: ShellKind;
  invoke(command: string, args: Json): Promise<BridgeResult>;
  listen(event: string, handler: (payload: Json) => void): () => void;
}

/** Global name under which a native shell exposes its {@link ShellBridge}. */
export const BRIDGE_KEY = "komaDirectorShell";

/** Electron IPC channel names, shared by shell-electron's main and preload. */
export const IPC_INVOKE = "komadirector:invoke";
/** Channel for events from the main process to the preload. */
export const IPC_EVENT = "komadirector:event";
