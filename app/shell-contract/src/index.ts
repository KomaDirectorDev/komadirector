/**
 * The shell contract v3: the only way the UI reaches a desktop shell (app/AGENTS.md, "Shell boundary").
 *
 * Commands are async requests with a JSON result (Tauri `invoke`); events are subscriptions that
 * return an unsubscribe function (Tauri `listen`). Every argument, result and payload is plain JSON:
 * no bytes, no class instances, no callbacks (rule 5). The zod schemas below are the source of truth;
 * both sides validate against them, and a future Rust shell mirrors them with serde types.
 */
export * from "./schema.ts";
export * from "./bridge.ts";
export * from "./secrets.ts";
