/**
 * The core's event stream (WebSocket `/events`). Events are not part of the OpenAPI spec, so their
 * types are written here; job payloads use the generated `JobView`. Reconnecting is left to
 * `partysocket`'s ReconnectingWebSocket.
 */
import ReconnectingWebSocket from "partysocket/ws";

import type { components } from "./generated/core-api.ts";

type JobView = components["schemas"]["JobView"];
type AssistantStatus = components["schemas"]["AssistantStatus"];
type AssistantEntry = components["schemas"]["AssistantEntry"];

/** What an assistant agent asks the UI to show. Arguments are checked by the UI. */
export type UiCommand = "show_workspace" | "select_gap" | "set_compare_mode";

/**
 * The opening an event belongs to (docs/design/project-opening.md, "Events"): the core stamps it where
 * the event started, `none` for the empty state. A client drops an event of an opening it has already
 * seen replaced. Absent from older cores and from app-wide events.
 */
export interface FromOpening {
  opening?: string;
}

/** File and byte progress snapshot of an active Save as copy. */
export interface SaveProgressSnapshot {
  done: number;
  total: number;
  copiedBytes: number;
  totalBytes: number;
}

/** An event the core sends on its WebSocket; project-scoped ones name the opening they belong to (`FromOpening`). */
export type CoreEvent =
  /** Starts every (re)connection; `opening` is the core's committed opening then, and `saveProgress` is present while Save as runs. */
  | ({ type: "hello"; apiVersion: string; saveProgress?: SaveProgressSnapshot } & FromOpening)
  /** A project changed; a transition also names the opening it replaced (`previousOpening`). */
  | ({ type: "project.changed"; op: string; previousOpening?: string } & FromOpening)
  /** Progress of an active Save as move/copy. */
  | ({ type: "project.save_progress"; active: boolean; done: number; total: number; copiedBytes: number; totalBytes: number } & FromOpening)
  /** Progress of an active batched cut import. */
  | ({ type: "import.progress"; done: number; total: number; imported: number; skipped: number } & FromOpening)
  | { type: "settings.changed" }
  /** Connection values or the status of a handed-over secret changed; never carries a value. */
  | { type: "connections.changed" }
  /** Project-scoped plugins were loaded, reloaded or unloaded. */
  | ({ type: "plugins.changed"; pluginIds: string[] } & FromOpening)
  | ({ type: "job.changed"; job: JobView } & FromOpening)
  | ({ type: "job.progress"; job: JobView } & FromOpening)
  | ({ type: "queue.changed"; paused: boolean } & FromOpening)
  | ({ type: "jobs.cleared"; ids: string[] } & FromOpening)
  | ({ type: "assistant.changed"; assistant: Omit<AssistantStatus, "entries"> } & FromOpening)
  | ({ type: "assistant.entry"; entry: AssistantEntry } & FromOpening)
  /** An assistant agent's change was recorded in the project (`runs/assistant/<id>.json`). */
  | ({ type: "assistant.record"; id: string } & FromOpening)
  | ({ type: "ui.command"; command: UiCommand; args: Record<string, unknown> } & FromOpening);

export type ConnectionState = "connecting" | "open" | "closed";

export interface SubscribeOptions {
  /** Called when the connection opens, drops or is being re-established. */
  onState?: (state: ConnectionState) => void;
  /** First reconnect delay in ms (grows up to `maxRetryMs`). */
  retryMs?: number;
  maxRetryMs?: number;
}

/** Subscribe to core events; reconnects until the returned function is called. */
export function subscribe(
  baseUrl: string,
  token: string,
  onEvent: (event: CoreEvent) => void,
  options: SubscribeOptions = {},
): () => void {
  const url = `${baseUrl.replace(/\/+$/, "").replace(/^http/, "ws")}/events?${new URLSearchParams({ token })}`;
  options.onState?.("connecting");
  const socket = new ReconnectingWebSocket(url, [], {
    minReconnectionDelay: options.retryMs ?? 250,
    maxReconnectionDelay: options.maxRetryMs ?? 5000,
  });
  let stopped = false;
  socket.addEventListener("open", () => options.onState?.("open"));
  socket.addEventListener("close", () => {
    options.onState?.("closed");
    if (!stopped) {
      options.onState?.("connecting");
    }
  });
  socket.addEventListener("message", (message: MessageEvent) => {
    if (typeof message.data !== "string") {
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(message.data);
    } catch {
      return; // not ours to crash on
    }
    if (typeof parsed === "object" && parsed !== null && "type" in parsed) {
      onEvent(parsed as CoreEvent);
    }
  });
  return () => {
    stopped = true;
    socket.close();
  };
}
