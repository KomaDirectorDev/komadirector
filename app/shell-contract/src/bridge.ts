import { z } from "zod";
import type { BridgeResult, ShellBridge, ShellErrorData, ShellErrorType } from "./ipc.ts";
import {
  type CommandName,
  type CommandResult,
  type EventName,
  type EventPayload,
  type InvokeArgs,
  type Json,
  type ShellKind,
  type Unsubscribe,
  commands,
  events,
  isCommandName,
} from "./schema.ts";

export {
  BRIDGE_KEY,
  type BridgeResult,
  IPC_EVENT,
  IPC_INVOKE,
  type ShellBridge,
  type ShellErrorData,
  type ShellErrorType,
} from "./ipc.ts";

export class ShellError extends Error {
  readonly type: ShellErrorType;
  constructor(type: ShellErrorType, message: string) {
    super(message);
    this.name = "ShellError";
    this.type = type;
  }
  toData(): ShellErrorData {
    return { type: this.type, message: this.message };
  }
}

/** What the UI programs against. */
export interface Shell {
  readonly kind: ShellKind;
  /** Resolves with the command's result or rejects with a {@link ShellError}. */
  invoke<K extends CommandName>(command: K, ...args: InvokeArgs<K>): Promise<CommandResult<K>>;
  listen<K extends EventName>(event: K, handler: (payload: EventPayload<K>) => void): Unsubscribe;
}

/** Wraps a bridge into the typed {@link Shell}, validating what comes back from the shell. */
export function createShell(bridge: ShellBridge): Shell {
  return {
    kind: bridge.kind,
    async invoke<K extends CommandName>(command: K, ...args: InvokeArgs<K>): Promise<CommandResult<K>> {
      const result = await bridge.invoke(command, (args[0] ?? null) as Json);
      if (!result.ok) throw new ShellError(result.error.type, result.error.message);
      const parsed = commands[command].result.safeParse(result.value);
      if (!parsed.success) throw new ShellError("Failed", `invalid ${command} result: ${z.prettifyError(parsed.error)}`);
      return parsed.data as CommandResult<K>;
    },
    listen<K extends EventName>(event: K, handler: (payload: EventPayload<K>) => void): Unsubscribe {
      return bridge.listen(event, (payload) => {
        const parsed = events[event].safeParse(payload);
        if (parsed.success) handler(parsed.data as EventPayload<K>);
        else console.error(`invalid ${event} payload`, z.prettifyError(parsed.error));
      });
    },
  };
}

/** A command handler: receives validated arguments, returns its JSON result. */
export type CommandHandlers = {
  [K in CommandName]: (args: z.output<(typeof commands)[K]["args"]>) => CommandResult<K> | Promise<CommandResult<K>>;
};

/**
 * The shell side of `invoke`: checks the command and its arguments against the contract,
 * runs the handler and turns every outcome into a {@link BridgeResult}. Shared by all TypeScript shells,
 * so they reject the same inputs in the same way.
 */
export async function dispatch(handlers: CommandHandlers, command: unknown, args: unknown): Promise<BridgeResult> {
  if (!isCommandName(command)) {
    return { ok: false, error: { type: "UnknownCommand", message: `unknown shell command: ${String(command)}` } };
  }
  const parsed = commands[command].args.safeParse(args ?? null);
  if (!parsed.success) {
    return { ok: false, error: { type: "InvalidArgs", message: `${command}: ${z.prettifyError(parsed.error)}` } };
  }
  try {
    const handler = handlers[command] as (a: unknown) => unknown;
    const value = (await handler(parsed.data)) ?? null;
    return { ok: true, value: JSON.parse(JSON.stringify(value)) as Json };
  } catch (e) {
    if (e instanceof ShellError) return { ok: false, error: e.toData() };
    return { ok: false, error: { type: "Failed", message: e instanceof Error ? e.message : String(e) } };
  }
}
