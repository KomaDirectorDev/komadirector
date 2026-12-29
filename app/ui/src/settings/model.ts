/**
 * The app settings dialog: pure helpers for its Connections, Agents and Default plugins
 * sections. Secrets never pass through here: the dialog sends them to the shell (`secrets.*`) and only
 * ever reads back whether one is set.
 */
import type { Schema } from "@komadirector/core-client";
import type { Plugin } from "../plugins/model.ts";
import { preferredPlugin } from "../workspaces/fill/model.ts";

export type ConnectionsView = Schema<"ConnectionsView">;
export type ConnectionValue = Schema<"ConnectionValueView">;
export type Role = Schema<"Role">;

/** The secrets the dialog can store; the same names as the shell contract's `SecretName`. */
export const GEMINI_KEY = "GEMINI_API_KEY";
/** Secret name for the ComfyUI connection token. */
export const COMFYUI_TOKEN = "KOMADIRECTOR_COMFYUI_TOKEN";
export type SecretName = typeof GEMINI_KEY | typeof COMFYUI_TOKEN;

// ------------------------------------------------------------------ secrets

/** What a secret field shows: never a value. */
export type SecretState =
  | { kind: "env"; env: string }
  | { kind: "stored" }
  | { kind: "unavailable" }
  | { kind: "none" };

/**
 * A secret's state from the core's view (`GET /connections`) and the shell's (`secrets.status`).
 * A real environment variable wins and locks the field; otherwise the shell's store says whether one is
 * set (the core may not have it yet when a hand-over failed, the shell's store is what the user saved).
 * While the shell cannot read its store (`shellFailed`), one the core does not have is `unavailable`, not
 * "not set".
 */
export function secretState(
  name: SecretName,
  connections: ConnectionsView | undefined,
  shellSet: boolean | undefined,
  shellFailed = false,
): SecretState {
  const core = connections?.secrets[name];
  if (core?.source === "env") return { kind: "env", env: name };
  if (shellSet ?? (core?.source === "stored")) return { kind: "stored" };
  if (shellFailed && shellSet === undefined) return { kind: "unavailable" };
  return { kind: "none" };
}

// ------------------------------------------------------------------ services

/** A service the Connections section configures, and how its plugins are recognised. */
export interface Service {
  id: "gemini" | "comfyui";
  label: string;
  /** The distribution that registers its plugins (`origin` is `<dist>:<entry point>`). */
  dist: RegExp;
  /** Plugin ids of the service when the origin does not tell (a plugin folder, a renamed package). */
  idPattern: RegExp;
}

/** The services of the Connections section, recognised by distribution name or plugin id. */
export const SERVICES: readonly Service[] = [
  { id: "gemini", label: "Gemini", dist: /^komadirector[-_]gemini:/i, idPattern: /\.gemini(-|$)/ },
  { id: "comfyui", label: "ComfyUI", dist: /^komadirector[-_]comfyui:/i, idPattern: /\.comfyui(-|$)/ },
];

/** The plugins that use a service: what "Check connection" checks. */
export function servicePlugins(plugins: readonly Plugin[], service: Service): Plugin[] {
  return plugins.filter((p) => service.dist.test(p.origin) || service.idPattern.test(p.id));
}

export interface HealthResult {
  status: string;
  message?: string | null;
}

/** One line for a connection check: `ok` with the plugin names, or the first problem. */
export function describeCheck(results: ReadonlyArray<[string, HealthResult]>): { ok: boolean; text: string } {
  if (results.length === 0) return { ok: false, text: "No plugin of this service is installed." };
  const bad = results.filter(([, h]) => h.status !== "ok");
  if (bad.length === 0) return { ok: true, text: `OK — ${results.map(([id]) => id).join(", ")}` };
  const [id, health] = bad[0]!;
  const more = bad.length > 1 ? ` (and ${bad.length - 1} more)` : "";
  return { ok: false, text: `${health.status === "unavailable" ? "Not available" : "Failed"} — ${id}: ${health.message ?? health.status}${more}` };
}

/** A non-secret value as a text field shows it: the saved value, or the variable's value when it wins. */
export function fieldText(value: ConnectionValue | undefined): string {
  if (!value) return "";
  return (value.source === "env" ? value.effective : value.value) ?? "";
}

/** The changed non-secret values, as `PUT /connections` takes them (empty clears a value). */
export function connectionChanges(
  saved: ConnectionsView | undefined,
  drafts: Partial<Record<"comfyuiUrl" | "comfyuiPacksDir" | "acpAgentCommand", string>>,
): Schema<"ConnectionsUpdate"> {
  const changes: Schema<"ConnectionsUpdate"> = {};
  for (const [field, draft] of Object.entries(drafts) as [keyof typeof drafts, string | undefined][]) {
    if (draft === undefined) continue;
    const current = saved?.[field];
    if (current?.source === "env") continue;
    const next = draft.trim();
    if (next !== (current?.value ?? "")) changes[field] = next === "" ? null : next;
  }
  return changes;
}

// ------------------------------------------------------------------ agents

/**
 * The ACP agents the Agents section lists, and the assistant panel selects from: one list, so an
 * agent configured here is the same agent in both places. The built-in three run a fixed command (the
 * same as their `prompt.acp-*` plugin); the custom one runs the command saved under Connections.
 */
export interface AgentEntry {
  /** The prompt plugin that runs this agent (`prompt.acp-<name>`); also the agent's id in the panel. */
  pluginId: string;
  label: string;
  kind: "builtin" | "custom";
  /** A built-in agent's command; the custom agent's comes from `acpAgentCommand`. */
  command?: readonly string[];
}

export const AGENTS: readonly AgentEntry[] = [
  { pluginId: "prompt.acp-agy", label: "Antigravity (agy)", kind: "builtin", command: ["agy", "acp"] },
  { pluginId: "prompt.acp-claude-code", label: "Claude Code", kind: "builtin", command: ["npx", "-y", "@agentclientprotocol/claude-agent-acp"] },
  { pluginId: "prompt.acp-codex", label: "Codex", kind: "builtin", command: ["npx", "-y", "@agentclientprotocol/codex-acp"] },
  { pluginId: "prompt.acp-custom", label: "Custom command", kind: "custom" },
];

/** An agent's state from its plugin: not installed, command found, or the reason it cannot run. */
export function agentState(plugin: Plugin | undefined): { ok: boolean; text: string } {
  if (!plugin) return { ok: false, text: "Plugin not installed" };
  if (plugin.unavailableReason === null) return { ok: true, text: "Command found" };
  return { ok: false, text: plugin.unavailableReason };
}

/**
 * A saved command as program and arguments: a JSON array, or one command line (whitespace separates,
 * quotes group; the forms `acpAgentCommand` accepts). Empty when it is neither.
 */
export function commandParts(value: string): string[] {
  const text = value.trim();
  if (text.startsWith("[")) {
    try {
      const parsed: unknown = JSON.parse(text);
      return Array.isArray(parsed) && parsed.length > 0 && parsed.every((p) => typeof p === "string" && p !== "") ? (parsed as string[]) : [];
    } catch {
      return [];
    }
  }
  const out: string[] = [];
  let current = "";
  let quote: '"' | "'" | null = null;
  let started = false;
  for (const ch of text) {
    if (quote) {
      if (ch === quote) quote = null;
      else current += ch;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      started = true;
    } else if (/\s/.test(ch)) {
      if (started) out.push(current);
      current = "";
      started = false;
    } else {
      current += ch;
      started = true;
    }
  }
  if (started) out.push(current);
  return out;
}

/** An agent the assistant panel can select: its command, or why it cannot run yet. */
export interface AssistantAgent {
  id: string;
  label: string;
  command: string[];
  ready: boolean;
  /** Why it is not ready (shown in the selector); empty when ready. */
  reason: string;
}

/**
 * The agents of the Agents section as the assistant panel offers them. A built-in agent is ready when its
 * plugin found its command; the custom agent when a command is saved (or set by the environment). The
 * core starts the command; an agent marked not ready can still be tried, but the panel prefers a ready one.
 */
export function assistantAgents(plugins: readonly Plugin[], connections: ConnectionsView | undefined): AssistantAgent[] {
  const byId = new Map(plugins.map((p) => [p.id, p]));
  return AGENTS.map((agent) => {
    if (agent.kind === "custom") {
      const command = commandParts(fieldText(connections?.acpAgentCommand));
      return { id: agent.pluginId, label: agent.label, command, ready: command.length > 0, reason: command.length > 0 ? "" : "No command set" };
    }
    const state = agentState(byId.get(agent.pluginId));
    return { id: agent.pluginId, label: agent.label, command: [...(agent.command ?? [])], ready: state.ok, reason: state.ok ? "" : state.text };
  });
}

/** The agent the panel uses: the saved choice while it is ready, else the first ready agent, else null. */
export function selectedAgent(agents: readonly AssistantAgent[], saved: string | null): AssistantAgent | null {
  const chosen = agents.find((a) => a.id === saved);
  if (chosen?.ready) return chosen;
  return agents.find((a) => a.ready) ?? null;
}

// ------------------------------------------------------------------ default plugins

/** Roles in the order the Default plugins section lists them. */
export const DEFAULT_PLUGIN_ROLES: readonly Role[] = ["segment", "preprocess", "prompt", "generate", "evaluate", "motion", "upscale", "render"];

export const ROLE_LABELS: Record<Role, string> = {
  segment: "Cut splitting",
  preprocess: "Preprocessing",
  prompt: "Prompt",
  generate: "Image generation",
  evaluate: "Evaluation",
  motion: "Motion",
  upscale: "Clip upscaling",
  render: "Export",
};

/**
 * The built-in order "Auto" follows per role (the workspaces pass the same lists): the first ready plugin
 * of the list, else the first ready plugin of the role.
 */
export const BUILTIN_PLUGIN_ORDER: Record<Role, readonly string[]> = {
  segment: ["segment.opencv", "segment.fake-gutters"],
  preprocess: [],
  prompt: ["prompt.template", "prompt.fake-template"],
  generate: ["generate.fake-blend"],
  evaluate: [],
  motion: [],
  upscale: [],
  render: ["render.webcodecs"],
};

/** The app (user) setting that holds a role's default plugin; never stored in a project. */
export const defaultPluginKey = (role: Role): string => `plugins.default.${role}`;

/** A stored default: a plugin id. Anything else reads as Auto. */
export const isDefaultPluginId = (value: unknown): value is string | null =>
  value === null || (typeof value === "string" && value.length > 0 && value.length <= 200);

export type DefaultPluginStatus =
  | { kind: "auto"; plugin: Plugin | null }
  | { kind: "ready"; plugin: Plugin }
  | { kind: "unavailable"; reason: string; fallback: Plugin | null };

/**
 * What a role's row says: Auto (and what it picks), the chosen plugin, or why the chosen plugin is not
 * used (it is gone or unavailable, so the role falls back to Auto).
 */
export function defaultPluginStatus(plugins: readonly Plugin[], role: Role, storedId: string | null): DefaultPluginStatus {
  const auto = preferredPlugin(plugins, role, BUILTIN_PLUGIN_ORDER[role]);
  const autoReady = auto && auto.unavailableReason === null ? auto : null;
  if (!storedId) return { kind: "auto", plugin: auto };
  const chosen = plugins.find((p) => p.id === storedId && p.role === role);
  if (!chosen) return { kind: "unavailable", reason: `${storedId} is not installed`, fallback: autoReady };
  if (chosen.unavailableReason !== null) {
    return { kind: "unavailable", reason: `${storedId}: ${chosen.unavailableReason}`, fallback: autoReady };
  }
  return { kind: "ready", plugin: chosen };
}
